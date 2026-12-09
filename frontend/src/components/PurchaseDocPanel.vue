<template>
  <div class="flex gap-4 items-start">
    <div class="flex-1 min-w-0 bg-white rounded-xl border border-surface-border p-4">
      <div class="flex items-center justify-between mb-3">
        <div class="flex items-center gap-2.5">
          <span class="text-sm font-semibold text-ink">{{ doc.name }}</span>
          <DocStatusPill :docstatus="doc.docstatus" :label="validLabel" />
          <span v-if="requiresReview && reviewed" class="text-[11px] font-medium text-brand-700 bg-brand-50 rounded-full px-2 py-0.5 flex items-center gap-1" :title="reviewedAt ? `Revisado el ${reviewedAt}` : ''">
            <svg class="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="3"><path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"/></svg>Revisado{{ reviewedBy ? ` · ${reviewedBy}` : "" }}
          </span>
        </div>
        <a v-if="deskRoute" class="doc-action" :href="`/app/${deskRoute}/${doc.name}`" target="_blank"><svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14"/></svg>ERPNext</a>
      </div>

      <!-- La OC de materia prima se abre en el panel ancho: sus datos en 4 columnas. -->
      <div class="grid gap-3" :class="doc.envio_taller ? 'grid-cols-2 lg:grid-cols-4' : 'grid-cols-2'">
        <div v-if="doc.supplier">
          <label class="field-label">Proveedor</label>
          <LinkInput
            v-if="!isValidated && editableSupplier"
            :model-value="form.supplier" doctype="Supplier" placeholder="Proveedor" class="text-xs"
            @update:model-value="onSupplierChange"
          />
          <div v-else class="field-input bg-surface-raised/60 truncate">{{ doc.supplier }}</div>
        </div>
        <!-- Moneda del proveedor (compras en USD…). En la orden y el presupuesto se
             elige; el recibo la hereda. El tipo de cambio se captura a mano o se toma
             el de referencia del sistema ("Usar el del sistema"). Al guardar con otra
             moneda, los precios se reexpresan en ella (ver _aplicar_moneda). -->
        <!-- «Compra con» (api/compra_intercompania.py): la razón social con la que se
             emite la orden. Con la otra, después del recibo siguen la remisión y el
             recibo internos hacia la del proyecto. Solo en borrador y sin recibos. -->
        <div v-if="doc.compra_con">
          <label class="field-label">Compra con</label>
          <select v-if="doc.compra_con.editable && !isValidated" :value="doc.compra_con.actual" class="field-input" @change="emit('compra-con', $event.target.value)">
            <option v-for="c in doc.compra_con.opciones" :key="c" :value="c">{{ c }}{{ c === doc.compra_con.proyecto ? ' (del proyecto)' : '' }}</option>
          </select>
          <div v-else class="field-input bg-surface-raised/60 truncate">{{ doc.compra_con.actual }}</div>
          <p v-if="doc.compra_con.otra" class="text-[11px] text-ink-light mt-1">Después se vende al costo a {{ doc.compra_con.proyecto }} (remisión y recibo internos).</p>
        </div>
        <div v-if="doc.has_currency">
          <label class="field-label">Moneda</label>
          <select v-if="!isValidated" v-model="form.currency" class="field-input">
            <option v-for="m in (doc.monedas || [])" :key="m.name" :value="m.name">{{ m.name }}{{ m.symbol ? ` (${m.symbol})` : "" }}</option>
          </select>
          <div v-else class="field-input bg-surface-raised/60">{{ doc.currency }}</div>
          <p v-if="!isValidated && form.currency && form.currency !== doc.currency" class="text-[11px] text-amber-700 mt-1">Al guardar, los precios se convierten a {{ form.currency }}.</p>
        </div>
        <div v-else-if="extranjera"><label class="field-label">Moneda</label><div class="field-input bg-surface-raised/60">{{ doc.currency }}</div></div>
        <div v-if="doc.edita_tipo_cambio && extranjera">
          <div class="flex items-center justify-between gap-2">
            <label class="field-label">Tipo de cambio <span class="text-ink-light font-normal">(1 {{ monedaActual }} = ? {{ doc.company_currency }})</span></label>
            <button v-if="!isValidated" type="button" class="text-[11px] text-brand-600 hover:text-brand-700 mb-1" :disabled="buscandoTc.v" @click="usarTipoCambioSistema">{{ buscandoTc.v ? "Buscando…" : "Usar el del sistema" }}</button>
          </div>
          <input v-if="!isValidated" v-model.number="form.conversion_rate" type="number" min="0" step="0.0001" class="field-input" :placeholder="form.currency !== doc.currency ? 'Se toma el del sistema al guardar' : 'Captúralo o usa el del sistema'" />
          <div v-else class="field-input bg-surface-raised/60">{{ doc.conversion_rate }}</div>
          <p v-if="buscandoTc.aviso" class="text-[11px] text-red-600 mt-1">{{ buscandoTc.aviso }}</p>
          <p v-if="!isValidated" class="text-[11px] text-ink-light mt-1">{{ doc.doctype === "Purchase Receipt" ? "Valúa la entrada al almacén. El que vale para la deuda con el proveedor es el de la factura." : "De referencia: el que vale para la contabilidad es el de la factura." }}</p>
        </div>
        <div v-if="doc.transaction_date"><label class="field-label">Fecha</label><div class="field-input bg-surface-raised/60">{{ doc.transaction_date }}</div></div>
        <div v-if="doc.has_posting_date">
          <label class="field-label">Fecha de recepción</label>
          <input v-if="!isValidated" v-model="form.posting_date" type="date" :max="hoyLocal" class="field-input" />
          <div v-else class="field-input bg-surface-raised/60">{{ form.posting_date || '—' }}</div>
        </div>
        <div v-if="doc.has_schedule_date">
          <label class="field-label">Fecha requerida</label>
          <input v-if="!isValidated" v-model="form.schedule_date" type="date" class="field-input" />
          <div v-else class="field-input bg-surface-raised/60">{{ form.schedule_date || '—' }}</div>
        </div>
        <div v-if="doc.has_valid_till">
          <label class="field-label">Vigencia</label>
          <input v-if="!isValidated" v-model="form.valid_till" type="date" class="field-input" />
          <div v-else class="field-input bg-surface-raised/60">{{ form.valid_till || '—' }}</div>
        </div>
        <div v-if="doc.has_payment_terms">
          <label class="field-label">Condiciones de pago</label>
          <select v-if="!isValidated" v-model="form.payment_terms_template" class="field-input"><option value="">— Sin plantilla —</option><option v-for="p in paymentTermsOptions" :key="p.name" :value="p.name">{{ p.name }}</option></select>
          <div v-else class="field-input bg-surface-raised/60 truncate">{{ form.payment_terms_template || '—' }}</div>
        </div>
        <div v-if="doc.has_tc">
          <label class="field-label">Términos y condiciones</label>
          <select v-if="!isValidated" v-model="form.tc_name" class="field-input"><option value="">— Sin términos —</option><option v-for="t in terminosPara(termsOptions, 'compra', form.supplier || doc.supplier, form.tc_name)" :key="t.name" :value="t.name">{{ t.name }}</option></select>
          <div v-else class="field-input bg-surface-raised/60 truncate">{{ form.tc_name || '—' }}</div>
        </div>
        <div v-if="doc.set_warehouse !== undefined"><label class="field-label">Almacén (aceptado)</label><div class="field-input bg-surface-raised/60 truncate">{{ doc.set_warehouse || (items[0] && items[0].warehouse) || '—' }}</div></div>
        <!-- «Enviar a» va por renglón (cada material puede ir a otro taller), abajo en
             la tabla. Solo se imprime en la orden (api/envio_oc.py). -->
        <div v-if="doc.has_shipping" class="col-span-2">
          <!-- Quién cobra el envío: el mismo proveedor del material (va en su factura,
               como siempre) o una paquetería externa, a la que se le crea su propia
               factura con IVA acreditable y retención de 4% si aplica (api/fletes.py). -->
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="field-label">Costo de envío <span v-if="shippingRequired" class="text-red-400">*</span><span v-else class="text-ink-light font-normal">(flete)</span><span v-if="fleteOtraMoneda" class="text-ink-light font-normal"> en {{ monedaFlete }}</span></label>
              <div v-if="!isValidated" class="flex items-center border rounded-lg focus-within:ring-2 focus-within:ring-brand-500/30 bg-white" :class="shippingRequired && !shippingCaptured ? 'border-red-300' : 'border-surface-border'">
                <span class="pl-3 pr-1 text-sm text-ink-light select-none">$</span>
                <input v-model.number="form.shipping_cost" type="number" min="0" step="0.01" placeholder="0.00" class="flex-1 min-w-0 py-2 pr-3 text-sm focus:outline-none bg-transparent" />
              </div>
              <div v-else class="field-input bg-surface-raised/60">${{ form.shipping_cost || 0 }}<span v-if="fleteOtraMoneda"> {{ monedaFlete }}</span></div>
              <p v-if="shippingRequired && !isValidated" class="text-[11px] text-ink-light mt-1">Obligatorio -- pon 0 si no hubo costo de envío.</p>
            </div>
            <div v-if="Number(form.shipping_cost) > 0 || form.flete_modo">
              <label class="field-label">¿Quién cobra el envío?</label>
              <select v-if="!isValidated" v-model="form.flete_modo" class="field-input">
                <option value="Lo cobra el proveedor">El mismo proveedor (en su factura)</option>
                <option value="Paquetería externa">Una paquetería externa</option>
              </select>
              <div v-else class="field-input bg-surface-raised/60">{{ form.flete_modo === "Paquetería externa" ? "Paquetería externa" : "El mismo proveedor" }}</div>
            </div>
            <template v-if="form.flete_modo === 'Paquetería externa' && (Number(form.shipping_cost) > 0 || isValidated)">
              <div>
                <label class="field-label">Proveedor de paquetería <span class="text-red-400">*</span></label>
                <LinkInput v-if="!isValidated" v-model="form.flete_proveedor" doctype="Supplier" :filters="FILTRO_TRANSPORTISTA" placeholder="Paquetería / transportista…" :error="!form.flete_proveedor" />
                <div v-else class="field-input bg-surface-raised/60 truncate">{{ form.flete_proveedor || "—" }}</div>
              </div>
              <div class="flex flex-col justify-end">
                <label class="flex items-center gap-1.5 text-[12px] text-ink-muted mb-2">
                  <input v-model="form.flete_incluye_iva" type="checkbox" :true-value="1" :false-value="0" :disabled="isValidated" />El costo de envío incluye IVA
                </label>
              </div>
              <p class="col-span-2 text-[11px] text-ink-light -mt-1">
                Al inventario va {{ fmtMoneda(baseFlete, monedaFlete) }} (sin IVA)<template v-if="monedaFlete !== monedaActual">, en {{ monedaFlete }} como lo cobra la paquetería; en el recibo ({{ monedaActual }}) se convierte al tipo de cambio</template>.
                Al validar el recibo se crea en borrador la factura del proveedor de paquetería con IVA acreditable y, si aplica, retención de 4%; ahí se adjuntan el CFDI y la carta porte.
                <a v-if="doc.factura_flete" :href="`/app/purchase-invoice/${doc.factura_flete}`" target="_blank" class="text-brand-600 hover:underline">Factura del flete: {{ doc.factura_flete }}</a>
              </p>
            </template>
            <!-- El mismo proveedor: según su CFDI, el envío lleva IVA o no (fletes.ajustar_iva_flete). -->
            <template v-if="form.flete_modo !== 'Paquetería externa' && Number(form.shipping_cost) > 0 && !doc.sin_alta_sat">
              <label class="col-span-2 flex items-center gap-1.5 text-[12px] text-ink-muted -mt-1">
                <input v-model="form.flete_cobra_iva" type="checkbox" :true-value="1" :false-value="0" :disabled="isValidated" />
                El proveedor cobra IVA sobre el envío
                <span class="text-ink-light">· {{ form.flete_cobra_iva ? `+ ${fmtMoneda(ivaFlete, monedaActual)} de IVA en su factura (no va al inventario)` : "sin IVA" }}</span>
              </label>
            </template>
          </div>
        </div>
      </div>

      <!-- Consumo por prenda × tallas del lote (api/consumo_oc.py): dato INTERNO para
           revisar que lo pedido cuadre con el costeo. No se imprime ni cambia la orden. -->
      <details v-if="(doc.consumo || []).length" open class="mt-4 border-t border-surface-border pt-2">
        <summary class="cursor-pointer text-[12px] text-ink-muted select-none">Consumo por prenda <span class="text-ink-light">· informativo, no se imprime</span></summary>
        <div v-for="m in doc.consumo" :key="m.item_code" class="mt-3 overflow-x-auto">
          <div class="flex items-baseline justify-between gap-3 text-[12px] text-ink-muted">
            <span class="text-ink">{{ m.item_name }}</span>
            <span class="tabular-nums">requerido {{ num(m.total) }} {{ m.uom }} · pedido {{ num(m.pedido) }} {{ m.pedido_uom }} · {{ Math.abs(m.diferencia) < 0.01 ? 'cuadra' : `diferencia ${m.diferencia > 0 ? '+' : ''}${num(m.diferencia)}` }}</span>
          </div>
          <table class="w-full text-[11.5px] mt-1 tabular-nums text-ink-muted">
            <thead><tr class="text-ink-light">
              <th class="py-1 text-left font-normal"></th>
              <th class="py-1 text-right font-normal pr-3">Por prenda</th>
              <th v-for="t in m.tallas" :key="t" class="py-1 text-right font-normal">{{ t }}</th>
              <th class="py-1 text-right font-normal">Total</th>
            </tr></thead>
            <tbody>
              <template v-for="(f, i) in m.filas" :key="i">
                <tr class="border-t border-surface-border/60">
                  <td class="py-0.5 pr-2 whitespace-nowrap text-ink">{{ f.genero }}<span v-if="f.extra"> · {{ f.extra }}</span></td>
                  <td class="py-0.5 pr-3 text-right text-ink-light">prendas</td>
                  <td v-for="(c, j) in f.prendas" :key="j" class="py-0.5 text-right">{{ c ? num(c) : '' }}</td>
                  <td class="py-0.5 text-right">{{ num(f.total_prendas) }}</td>
                </tr>
                <tr>
                  <td></td>
                  <td class="py-0.5 pr-3 text-right whitespace-nowrap">× {{ num(f.consumo) }} {{ m.uom }}</td>
                  <td v-for="(c, j) in f.material" :key="j" class="py-0.5 text-right">{{ c ? num(c) : '' }}</td>
                  <td class="py-0.5 text-right text-ink whitespace-nowrap">{{ num(f.total_material) }} {{ m.uom }}</td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </details>

      <!-- Pide más material que lo propuesto: se avisa aquí y va en la validación. -->
      <div v-if="hayExcedente" class="mb-2 rounded-lg bg-amber-50 ring-1 ring-amber-200 px-3 py-2 text-[12px] text-amber-900">
        <b>Pides más material que lo propuesto.</b> Hasta 5 % por material; al mandarla a validación, Dirección ve qué material, cuánto más y el porcentaje.
      </div>
      <table class="w-full text-sm mt-3">
        <thead><tr class="text-left text-xs font-semibold text-ink-light border-b border-surface-border"><th class="py-2">Artículo</th><th class="py-2 w-20 text-right">Cant.</th><th class="py-2 w-16">UOM</th><th v-if="hasRate" class="py-2 w-24 text-right">Precio<span v-if="doc.currency && doc.currency !== doc.company_currency"> {{ doc.currency }}</span></th><th v-if="conImportes" class="py-2 w-28 text-right">Importe</th><th v-if="showWarehouse && !conImportes" class="py-2">Almacén</th></tr></thead>
        <tbody>
          <template v-for="it in filas" :key="it.name">
          <tr :class="conEnvio ? '' : 'border-b border-surface-border/60'">
            <td class="py-1.5 pr-2 font-mono text-[12px]">
              {{ it.item_code }}
              <span v-if="it._piezas > 1" class="ml-1.5 font-sans text-[11px] text-ink-muted">· {{ it._piezas }} piezas</span>
              <span v-if="conImportes && it.producto_terminado" class="block font-sans text-[11px] text-ink-light">{{ it.producto_terminado }}</span>
              <!-- Corregir la UDM del ARTÍCULO sin salir de la orden: el factor de un
                   múltiplo o el check de "paquete completo". Es dato maestro, así que
                   se ofrece aunque la orden ya esté validada (arregla lo que sigue,
                   no esta orden). -->
              <button
                v-if="!agrupaPiezas" type="button"
                class="block mt-0.5 font-sans text-[11px] text-brand-600 hover:text-brand-700"
                title="Corregir las unidades de medida de este artículo: factores de conversión y si se compra en paquete completo"
                @click="abrirMultiploCompra(it)"
              >UDM y múltiplos…</button>
            </td>
            <td class="py-1.5 pr-2 align-top"><input v-if="!isValidated && editableQty && !agrupaPiezas" v-model.number="it.qty" type="number" min="0" class="field-input text-right" /><span v-else class="block text-right">{{ it.qty }}</span>
              <!-- Pedir más que lo propuesto (api/excedente_oc.py): hasta 5 %, con validación. -->
              <span v-if="excedenteDe(it)" class="block text-right text-[11px] leading-tight mt-0.5 whitespace-nowrap"
                    :class="excedenteDe(it).pasa ? 'text-red-600 font-medium' : excedenteDe(it).extra > 0 ? 'text-amber-700' : 'text-ink-light'"
                    :title="`Propuesto: ${fmtN(it.stock_qty_propuesta)} ${it.stock_uom}. Se puede pedir hasta ${fmtN(excedenteDe(it).tope)} ${it.stock_uom} (+5 %).`">
                <template v-if="excedenteDe(it).pasa">Máx. +5 %</template>
                <template v-else-if="excedenteDe(it).extra > 0">+{{ fmtN(excedenteDe(it).extra) }} {{ it.stock_uom }} · +{{ excedenteDe(it).pct }} %</template>
                <template v-else>propuesto {{ fmtN(it.stock_qty_propuesta / (Number(it.conversion_factor) || 1)) }}</template>
              </span>
              <!-- Recibo en borrador: aviso EN VIVO si pasa del 5 % sobre la OC (al validar,
                   lo de más queda como rechazado; mientras tanto no se registra nada). -->
              <span v-if="sobraRecibo(it) > 0" class="block text-right text-[11px] leading-tight mt-0.5 text-red-600 font-medium whitespace-nowrap"
                    :title="`La OC pide ${fmtN(it.po_stock)} ${it.stock_uom || it.uom}; se aceptan hasta ${fmtN(it.tope_stock)} (+${it.tolerancia_pct} %).`">
                +{{ fmtN(sobraRecibo(it)) }} sobre el {{ it.tolerancia_pct }} %
              </span>
            </td>
            <td class="py-1.5 pr-2">
              <LinkInput
                v-if="!isValidated && editableUom && !agrupaPiezas"
                :model-value="it.uom" doctype="UOM" placeholder="UDM" class="w-24 text-xs"
                :options="uomOptionsPorItem[it.item_code] || []"
                extra-action-label="+ Agregar múltiplo de compra"
                @update:model-value="onUomChange(it, $event)"
                @extra-action="abrirMultiploCompra(it)"
              />
              <span v-else class="text-ink-muted text-xs">{{ it.uom }}</span>
            </td>
            <td v-if="hasRate" class="py-1.5 pr-2"><input v-if="!isValidated && it.has_rate && !agrupaPiezas" v-model.number="it.rate" type="number" min="0" step="0.01" class="field-input text-right" /><span v-else class="block text-right">{{ it.rate }}</span><span v-if="enPesos(it.rate) !== null" class="block text-right text-[11px] text-ink-muted tabular-nums" title="Solo de referencia: el precio en pesos al tipo de cambio de la orden">≈ {{ enPesos(it.rate) }}</span></td>
            <td v-if="conImportes" class="py-1.5 pr-2 text-right tabular-nums font-medium">{{ dinero(importe(it)) }}</td>
            <td v-if="showWarehouse && !conImportes" class="py-1.5 pr-2 text-ink-muted text-xs">{{ it.warehouse }}</td>
          </tr>
          <!-- Envío de ESTE material (api/envio_oc.py): a dónde va y de qué forma. Se
               imprime en la orden; en el sistema entra a tu almacén como siempre. -->
          <tr v-if="conEnvio" class="border-b border-surface-border/60">
            <td :colspan="colsTabla" class="pb-2.5 pt-0.5">
              <div class="rounded-lg bg-surface-raised/50 border border-surface-border/70 px-2.5 py-2">
                <div v-if="!isValidated" class="grid grid-cols-1 lg:grid-cols-3 gap-2">
                  <div>
                    <label class="block text-[10.5px] font-medium uppercase tracking-wide text-ink-light mb-0.5">Enviar a</label>
                    <select :value="destinoDe(it)" class="field-input !py-1 !text-[12px] w-full" @change="ponerDestino(it, $event.target.value)">
                      <option value="">— Sin indicar —</option>
                      <option v-if="doc.envio_taller.compania?.name" value="__compania__">{{ doc.envio_taller.compania.name }} (nuestra compañía)</option>
                      <option v-for="t in doc.envio_taller.talleres" :key="t.supplier" :value="t.supplier">{{ t.supplier_name }}{{ usaMaterial(it, t.supplier) ? ' · usa este material' : '' }}</option>
                    </select>
                  </div>
                  <div v-if="destinoDe(it) && direccionesDe(it).length">
                    <label class="block text-[10.5px] font-medium uppercase tracking-wide text-ink-light mb-0.5">Dirección</label>
                    <select v-model="it.enviar_a_direccion" class="field-input !py-1 !text-[12px] w-full">
                      <option value="">— Sin dirección —</option>
                      <option v-for="d in direccionesDe(it)" :key="d.name" :value="d.name">{{ d.texto.replace(/\n/g, ' · ') }}</option>
                    </select>
                  </div>
                  <div v-if="destinoDe(it)">
                    <label class="block text-[10.5px] font-medium uppercase tracking-wide text-ink-light mb-0.5">Forma de envío</label>
                    <div class="grid grid-cols-3 gap-1">
                      <button
                        v-for="f in FORMAS_ENVIO" :key="f.valor" type="button"
                        class="rounded-md border px-1.5 py-1 text-[11px] leading-tight text-center transition-colors"
                        :class="it.forma_envio === f.valor ? 'border-brand-500 bg-brand-50 text-brand-700 font-semibold' : 'border-surface-border bg-white text-ink-muted hover:border-brand-300'"
                        :title="f.ayuda"
                        @click="it.forma_envio = it.forma_envio === f.valor ? '' : f.valor"
                      >{{ f.etiqueta }}</button>
                    </div>
                  </div>
                </div>
                <div v-else class="text-[12px] text-ink-muted">
                  <span class="text-ink-light">Enviar a:</span> {{ textoDestino(it) }}
                  <template v-if="it.enviar_a_direccion"> · {{ (direccionesDe(it).find((d) => d.name === it.enviar_a_direccion)?.texto || '').replace(/\n/g, ' · ') }}</template>
                  <span v-if="it.forma_envio" class="block"><span class="text-ink-light">Forma de envío:</span> {{ FORMAS_ENVIO.find((f) => f.valor === it.forma_envio)?.etiqueta }}</span>
                </div>
              </div>
            </td>
          </tr>
          </template>
        </tbody>
        <tfoot v-if="conImportes && doc.net_total != null" class="text-[12.5px]">
          <tr><td :colspan="hasRate ? 4 : 3" class="pt-2.5 pr-2 text-right text-ink-muted">Subtotal</td><td class="pt-2.5 pr-2 text-right tabular-nums">{{ dinero(doc.net_total) }}</td></tr>
          <tr><td :colspan="hasRate ? 4 : 3" class="py-1 pr-2 text-right text-ink-muted">{{ doc.sin_alta_sat ? "IVA · sin alta en el SAT" : "IVA" }}</td><td class="py-1 pr-2 text-right tabular-nums">{{ dinero(doc.total_taxes_and_charges) }}</td></tr>
          <tr class="border-t border-surface-border"><td :colspan="hasRate ? 4 : 3" class="pt-1.5 pr-2 text-right font-semibold text-ink">Total</td><td class="pt-1.5 pr-2 text-right tabular-nums font-semibold text-ink text-[14px]">{{ dinero(doc.grand_total) }}</td></tr>
        </tfoot>
      </table>
      <p v-if="helpText" class="text-[12px] text-ink-muted mt-2 flex items-center gap-1.5"><svg class="w-3.5 h-3.5 text-green-500 flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>{{ helpText }}</p>

      <!-- `sinAcciones`: dentro de un PanelLateral los botones viven en el PIE del
           panel, no aquí (regla del diseño v2: las acciones siempre en el mismo
           lugar). No se duplica lógica -- el pie emite estos mismos eventos. -->
      <div v-if="!sinAcciones" class="flex items-center gap-2 mt-3 flex-wrap">
        <button v-if="showPullPrices && !isValidated" :disabled="advancing" class="doc-action" @click="emit('pull-prices')"><svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"/></svg>Jalar precios</button>
        <button v-if="showPreviewButton" class="doc-action" @click="emit('preview')"><svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"/><path stroke-linecap="round" stroke-linejoin="round" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z"/></svg>Vista previa</button>
        <button v-if="showSend && isValidated" :disabled="advancing" class="doc-action" @click="emit('send')"><svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M12 19l9 2-9-18-9 18 9-2zm0 0v-8"/></svg>Enviar</button>
        <div class="flex-1"></div>
        <template v-if="!isValidated">
          <button :disabled="advancing" class="doc-action" @click="emit('save')">Guardar</button>
          <button
            v-if="requiresReview && !reviewed"
            :disabled="advancing || !puedeRevisar"
            class="h-8 px-3.5 text-[13px] font-semibold text-brand-700 bg-brand-50 rounded-lg hover:bg-brand-100 disabled:opacity-50 flex items-center gap-1.5"
            :title="puedeRevisar ? 'Marca la revisión intermedia -- requisito antes de Validar' : `Necesitas el rol 'Revisor de Documentos Yelke' para revisar`"
            @click="emit('review')"
          >
            <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>Revisar
          </button>
          <button
            :disabled="advancing || validateBlocked"
            class="h-8 px-3.5 text-[13px] font-semibold text-white bg-brand-500 rounded-lg hover:bg-brand-600 disabled:opacity-50 flex items-center gap-1.5"
            :title="validateDisabledReason"
            @click="onValidateClick"
          >
            <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>{{ validateLabel }}
          </button>
        </template>
        <span v-else-if="validatedText" class="text-[13px] text-green-700 font-medium flex items-center gap-1.5"><svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>{{ validatedText }}</span>
      </div>
    </div>

    <div v-if="inlinePreviewUrl" class="w-[360px] flex-shrink-0 border border-surface-border rounded-lg overflow-hidden">
      <div style="height: 62vh; overflow: auto;">
        <iframe :key="previewKey" :src="inlinePreviewUrl" style="width: 182%; height: 182%; transform: scale(0.55); transform-origin: top left; border: 0;" title="Vista previa del documento"></iframe>
      </div>
    </div>
  </div>

  <MultiploCompraModal
    :open="multiploModal.open" :item-code="multiploModal.itemCode"
    @cancel="multiploModal.open = false"
    @saved="onMultiploGuardado"
  />
</template>

<script setup>
import { computed, reactive, watch } from "vue";
import DocStatusPill from "./DocStatusPill.vue";
import LinkInput from "./LinkInput.vue";
import MultiploCompraModal from "./MultiploCompraModal.vue";
import { call, FILTRO_TRANSPORTISTA } from "@/utils/frappe.js";
import { terminosPara } from "@/utils/terminos.js";

// Recibos sin fecha futura (ver contabilidad.sin_fecha_futura).
const hoyLocal = new Date().toLocaleDateString("en-CA");

// Panel genérico para ver/editar CUALQUIER documento de compra-producción (OC, RFQ,
// Presupuesto de proveedor, Recibo de compra, OC de subcontratación...) -- todos
// comparten la misma forma gracias al backend genérico (get_documento_compra /
// guardar_documento_compra). Un componente, muchos usos: evita repetir el mismo
// bloque de cabecera + tabla + acciones cinco veces.
const props = defineProps({
  doc: { type: Object, required: true },
  items: { type: Array, required: true },
  form: { type: Object, required: true },
  deskRoute: { type: String, default: "" },
  paymentTermsOptions: { type: Array, default: () => [] },
  termsOptions: { type: Array, default: () => [] },
  showPullPrices: { type: Boolean, default: false },
  showSend: { type: Boolean, default: true },
  showPreviewButton: { type: Boolean, default: false },
  inlinePreviewUrl: { type: String, default: "" },
  previewKey: { type: [Number, String], default: 0 },
  showWarehouse: { type: Boolean, default: false },
  // Solo la Orden de Compra de materia prima la pone en true -- ahí es donde tiene
  // sentido ajustar la UDM al proveedor real que se terminó eligiendo (puede vender en
  // una unidad distinta a la que se costeó o a la que trae la Solicitud de Material).
  // RFQ, Presupuesto de proveedor, Recibo y las órdenes de subcontratación (que usan
  // este mismo panel) se quedan en el valor por defecto y siguen de solo lectura.
  editableUom: { type: Boolean, default: false },
  // Igual que editableUom: solo la Orden de Compra de materia prima la pone en true --
  // puede hacer falta cambiar de proveedor sobre la marcha (ej. el proveedor del lote 2
  // no tiene material). Al guardar, el precio de cada línea se recalcula solo para el
  // proveedor nuevo (ver guardar_documento_compra / _precio_para_oc).
  editableSupplier: { type: Boolean, default: false },
  // Solo la Orden de Compra de materia prima la pone en false -- ahí la cantidad
  // YA viene bien calculada sola (redondeo a paquete completo + reparto del
  // sobrante entre lotes, ver mr_crear_oc/_es_compra_por_paquete) y respeta el
  // saldo de la Solicitud de Material; editarla a mano aquí se lo saltaría sin que
  // nada lo detecte. El resto de documentos (RFQ, Presupuesto, Recibo,
  // subcontratación) siguen editables como siempre.
  editableQty: { type: Boolean, default: true },
  sinAcciones: { type: Boolean, default: false },
  // Columna de importe y totales al pie (subtotal, IVA, total). En la orden a un
  // taller, el importe de cada renglón agrupado es la suma de todas sus piezas.
  conImportes: { type: Boolean, default: false },
  helpText: { type: String, default: "" },
  validateLabel: { type: String, default: "Validar" },
  validatedText: { type: String, default: "Validada" },
  advancing: { type: Boolean, default: false },
  // Cuando el documento lo requiere (hoy: Recibo de compra), el costo de envío no se
  // puede dejar vacío -- 0 es válido (significa "no hubo"), pero null/"" bloquea el
  // click de Validar antes de siquiera llamar al backend (que también lo bloquea).
  shippingRequired: { type: Boolean, default: false },
  // Doble validación (Enviar -> Revisor -> Aprobador) -- hoy solo la Orden de Compra
  // (materia prima y subcontratada) trae requiresReview=true; para el resto de
  // documentos que usan este mismo panel (RFQ, Presupuesto, Recibo...) estas props
  // se quedan en su default y el botón Validar se comporta exactamente como antes.
  requiresReview: { type: Boolean, default: false },
  reviewed: { type: Boolean, default: false },
  reviewedBy: { type: String, default: "" },
  reviewedAt: { type: String, default: "" },
  puedeRevisar: { type: Boolean, default: true },
  puedeAprobar: { type: Boolean, default: true },
});
const emit = defineEmits(["save", "validate", "review", "pull-prices", "send", "preview", "shipping-missing", "compra-con"]);
const ivaFlete = computed(() => Math.round((Number(props.form.shipping_cost) || 0) * 16) / 100);
// Base sin IVA del flete externo (lo que se suma al inventario).
const baseFlete = computed(() => {
  const v = Number(props.form.shipping_cost) || 0;
  return props.form.flete_incluye_iva ? Math.round((v / 1.16) * 100) / 100 : v;
});
// Moneda que tendrá el documento al guardar (la elegida o la que ya trae).
const monedaActual = computed(() => props.form.currency || props.doc?.currency || "");
// El costo de envío va en la moneda de quien lo cobra: la paquetería externa (la de su
// cuenta, normalmente pesos) o el mismo proveedor (la del documento, va en su factura).
const monedaTransportista = reactive({ proveedor: null, moneda: "" });
watch(() => [props.form.flete_modo, props.form.flete_proveedor], async ([modo, prov]) => {
  if (modo !== "Paquetería externa" || !prov || prov === monedaTransportista.proveedor) return;
  monedaTransportista.proveedor = prov;
  monedaTransportista.moneda = prov === props.doc?.flete_proveedor && props.doc?.flete_moneda ? props.doc.flete_moneda : "";
  try {
    monedaTransportista.moneda = await call("costeo_yelke.api.costeo_api.moneda_de_proveedor",
      { supplier: prov, company: props.doc?.company });
  } catch { /* se queda con la que traía el documento */ }
}, { immediate: true });
const monedaFlete = computed(() => {
  if (props.form.flete_modo === "Paquetería externa" && props.form.flete_proveedor)
    return monedaTransportista.moneda || props.doc?.company_currency || "MXN";
  return monedaActual.value || "MXN";
});
const fleteOtraMoneda = computed(() => monedaFlete.value !== (props.doc?.company_currency || "MXN") || monedaFlete.value !== monedaActual.value);
function fmtMoneda(v, moneda) {
  try { return `${Number(v || 0).toLocaleString("es-MX", { style: "currency", currency: moneda || "MXN" })}${moneda && moneda !== "MXN" ? ` ${moneda}` : ""}`; }
  catch { return `$${Number(v || 0).toFixed(2)} ${moneda || ""}`; }
}
const extranjera = computed(() => !!monedaActual.value && !!props.doc?.company_currency && monedaActual.value !== props.doc.company_currency);
const buscandoTc = reactive({ v: false, aviso: "" });
/** "Usar el del sistema": el tipo de cambio de referencia de la fecha del documento
 *  (Currency Exchange / proveedor de ERPNext). Siempre se puede corregir a mano. */
async function usarTipoCambioSistema() {
  buscandoTc.v = true;
  try {
    const r = await call("costeo_yelke.api.costeo_api.tipo_cambio_referencia", {
      moneda: monedaActual.value, company: props.doc.company,
      fecha: props.form.posting_date || props.doc.posting_date || props.doc.transaction_date || null,
    });
    buscandoTc.aviso = r.tipo_cambio ? "" : "El sistema no tiene tipo de cambio para esa fecha; captúralo a mano.";
    if (r.tipo_cambio) props.form.conversion_rate = r.tipo_cambio;
  } finally { buscandoTc.v = false; }
}
// Al cambiar de moneda se suelta el tipo de cambio para que el backend tome el del
// día (o el que se capture después); al volver a la moneda guardada, regresa el suyo.
watch(() => props.form.currency, (nueva, vieja) => {
  if (!vieja || nueva === vieja) return;
  props.form.conversion_rate = nueva === props.doc?.currency ? props.doc?.conversion_rate : null;
});

const isValidated = computed(() => Number(props.doc.docstatus) === 1);
const tallerDe = (supplier) =>
  (props.doc.envio_taller?.talleres || []).find((t) => t.supplier === supplier) || null;
// «Enviar a» por renglón: un taller, la propia compañía de la orden (la del proyecto,
// la única que se ofrece) o sin indicar. Con la compañía, «Nosotros vamos por él».
const destinoDe = (it) => (it.enviar_a_taller ? it.enviar_a_taller : (Number(it.enviar_a_compania) ? "__compania__" : ""));
const direccionesDe = (it) => {
  if (it.enviar_a_taller) return tallerDe(it.enviar_a_taller)?.direcciones || [];
  if (Number(it.enviar_a_compania)) return props.doc.envio_taller?.compania?.direcciones || [];
  return [];
};
function ponerDestino(it, valor) {
  it.enviar_a_taller = valor && valor !== "__compania__" ? valor : "";
  it.enviar_a_compania = valor === "__compania__" ? 1 : 0;
  if (!valor) it.forma_envio = "";
  it.enviar_a_direccion = direccionesDe(it)[0]?.name || "";
}
const FORMAS_ENVIO = [
  { valor: "Recolección", etiqueta: "Recolección", ayuda: "Nosotros vamos por el material con el proveedor" },
  { valor: "Paquetería", etiqueta: "Paquetería", ayuda: "El proveedor lo manda por paquetería externa" },
  { valor: "Entrega del proveedor", etiqueta: "Entrega del proveedor", ayuda: "El proveedor lo entrega con sus propias unidades" },
];
const conEnvio = computed(() => !!props.doc.envio_taller && !agrupaPiezas.value);
/** Pedir más que lo propuesto (api/excedente_oc.py), en unidades de stock. */
const TOPE_EXCEDENTE = 5;
function excedenteDe(it) {
  if (props.doc?.doctype !== "Purchase Order" || props.doc?.is_subcontracted) return null;
  const prop = Number(it.stock_qty_propuesta) || 0;
  if (prop <= 0) return null;
  const cf = Number(it.conversion_factor) || 1;
  const pedido = (Number(it.qty) || 0) * cf;
  let tope = prop * (1 + TOPE_EXCEDENTE / 100);
  if (it.paquete && cf > 1) tope = Math.max(tope, Math.ceil(prop / cf - 1e-6) * cf);
  const extra = pedido - prop;
  return { extra: extra > 1e-6 ? extra : 0, pct: Math.round((extra / prop) * 1000) / 10, tope, pasa: pedido > tope + 1e-6 };
}
/** Recibo en borrador: lo capturado de más sobre el tope de la OC (+5 %), en stock. */
function sobraRecibo(it) {
  if (props.doc?.doctype !== "Purchase Receipt" || isValidated.value || it.tope_stock == null) return 0;
  const sobra = (Number(it.qty) || 0) * (Number(it.conversion_factor) || 1) - Number(it.tope_stock);
  return sobra > 1e-6 ? sobra : 0;
}
defineExpose({ sobraRecibo });
const hayExcedente = computed(() => (props.items || []).some((it) => (excedenteDe(it)?.extra || 0) > 0));
const fmtN = (n) => Number(n || 0).toLocaleString("es-MX", { maximumFractionDigits: 3 });
const colsTabla = computed(() => 3 + (hasRate.value ? 1 : 0) + (props.conImportes ? 1 : 0) + (props.showWarehouse && !props.conImportes ? 1 : 0));
const textoDestino = (it) => {
  if (it.enviar_a_taller) return tallerDe(it.enviar_a_taller)?.supplier_name || it.enviar_a_taller;
  if (Number(it.enviar_a_compania)) return props.doc.envio_taller?.compania?.name || "Nuestra compañía";
  return "— Sin indicar —";
};
const num = (v) => new Intl.NumberFormat("es-MX", { maximumFractionDigits: 3 }).format(Number(v) || 0);
const usaMaterial = (it, supplier) =>
  ((props.doc.envio_taller?.por_item || {})[it.item_code]?.talleres || []).includes(supplier);
// Importe del renglón: el agrupado por piezas trae la suma de sus piezas (_importe).
const importe = (it) => (it._importe != null ? it._importe : (it.amount != null ? it.amount : (Number(it.qty) || 0) * (Number(it.rate) || 0)));
const dinero = (v) => new Intl.NumberFormat("es-MX", { style: "currency", currency: props.doc?.currency || "MXN" }).format(Number(v) || 0);
const hasRate = computed(() => props.items.some((i) => i.has_rate));

// Maquila por pieza: el documento lleva un renglón por PIEZA (frente, espalda,
// puños...) porque es lo que permite moverlas por separado, pero el precio del
// servicio se cobra una sola vez por prenda y viaja completo en una de ellas.
// Mostrar los renglones crudos deja la pantalla con el mismo servicio repetido y
// casi todos en $0. Aquí se agrupan igual que el formato impreso del taller: un
// renglón por servicio y producto, cantidad en PRENDAS y precio por prenda.
// Solo aplica cuando el backend mandó `prendas` (OC de subcontratación).
const agrupaPiezas = computed(() => props.items.some((i) => Number(i.prendas) > 0));
const filas = computed(() => {
  if (!agrupaPiezas.value) return props.items;
  const grupos = new Map();
  for (const it of props.items) {
    const prendas = Number(it.prendas) || 0;
    if (!prendas) { grupos.set(`solo:${it.name}`, { ...it, _piezas: 0 }); continue; }
    const k = `${it.item_code}||${it.producto_terminado || ""}`;
    const g = grupos.get(k);
    if (g) { g._importe += Number(it.amount) || 0; g._piezas += 1; }
    else {
      grupos.set(k, {
        ...it, name: k, qty: prendas, uom: "prendas",
        _importe: Number(it.amount) || 0, _piezas: 1,
      });
    }
  }
  return [...grupos.values()].map((g) => ({
    ...g,
    rate: g._piezas ? Math.round((g._importe / (Number(g.qty) || 1)) * 100) / 100 : g.rate,
  }));
});
const shippingCaptured = computed(() => props.form.shipping_cost !== null && props.form.shipping_cost !== "" && props.form.shipping_cost !== undefined);
const validateDisabledReason = computed(() => {
  if (!props.requiresReview) return "";
  if (!props.reviewed) return "Esta orden necesita revisión antes de poder validarse";
  if (!props.puedeAprobar) return "Necesitas el rol 'Aprobador de Documentos Yelke' para validar";
  return "";
});
const validateBlocked = computed(() => !!validateDisabledReason.value);
function onValidateClick() {
  if (validateBlocked.value) return;
  if (props.shippingRequired && !shippingCaptured.value) {
    emit("shipping-missing");
    return;
  }
  emit("validate");
}
// "Enviado" -- solo aplica a documentos con enviado_el (por ahora, Purchase Order,
// vía el botón Enviar) -- para el resto (RFQ, SQ, recibos) el campo simplemente no
// viene y este estado nunca se muestra.
const validLabel = computed(() => {
  if (!isValidated.value) return "Borrador";
  return props.doc.enviado_el ? "Enviado" : "Validado";
});

// El selector de UDM de una línea SOLO debe ofrecer las UDM que ese artículo ya
// tiene dadas de alta (get_item_uoms) -- no el catálogo completo de UDM del
// sistema (ver LinkInput `options`, que desactiva la búsqueda en servidor). Un
// artículo nuevo en la lista dispara la carga sola (watch de abajo); "+ Agregar
// múltiplo de compra" la refresca al agregar una.
const uomOptionsPorItem = reactive({});
async function cargarUomsItem(itemCode, forzar = false) {
  if (!itemCode || (!forzar && uomOptionsPorItem[itemCode])) return;
  try {
    const r = await call("costeo_yelke.api.item_api.get_item_uoms", { item_code: itemCode });
    uomOptionsPorItem[itemCode] = (r.uoms || []).map((u) => ({ value: u.uom, description: u.uom }));
  } catch {
    uomOptionsPorItem[itemCode] = [];
  }
}
watch(() => props.items, (items) => {
  (items || []).forEach((it) => cargarUomsItem(it.item_code));
}, { immediate: true, deep: false });

// Recálculo instantáneo al cambiar UDM o proveedor -- sin esto había que dar clic
// en Guardar para ver la cantidad/precio nuevos (guardar_documento_compra hacía la
// cuenta, pero solo al guardar). preview_conversion_uom_oc usa exactamente la
// misma lógica que el guardado real (_convertir_uom_compra / _precio_para_oc), así
// que lo que se ve aquí es lo mismo que va a quedar guardado.
// Hace la conversión de verdad (llama al servidor) y aplica el resultado a la fila
// -- separado de onUomChange para que también se pueda forzar SIN el atajo de
// "misma UDM que ya tenía" (ver onMultiploGuardado: corregir el factor de un
// múltiplo que la fila YA tiene seleccionado también debe recalcular, aunque la
// UDM en sí no haya cambiado de nombre -- si no, la fila se quedaba con la
// cantidad vieja calculada con el factor equivocado).
// Tipo de cambio con el que van los precios de la orden (los sugeridos salen en pesos):
// el capturado, o el del documento si no se ha cambiado de moneda. En pesos es 1.
function tipoCambioVigente() {
  const moneda = props.form.currency || props.doc.currency;
  return props.form.conversion_rate || (moneda === props.doc.currency ? props.doc.conversion_rate : null) || null;
}
// Referencia en pesos de un precio en otra moneda (al tipo de cambio de la orden).
const pesosFmt = new Intl.NumberFormat("es-MX", { style: "currency", currency: "MXN" });
function enPesos(precio) {
  const mc = props.doc?.company_currency;
  if (!mc || !monedaActual.value || monedaActual.value === mc || !precio) return null;
  const tc = Number(tipoCambioVigente());
  return tc > 0 ? `${pesosFmt.format(Number(precio) * tc)} ${mc}` : null;
}
async function aplicarPreviewUom(row, nuevoUom) {
  row.uom = nuevoUom; // se ve el cambio de inmediato; se corrige abajo si hace falta
  try {
    const r = await call("costeo_yelke.api.costeo_api.preview_conversion_uom_oc", {
      item_code: row.item_code, qty: row.qty, conversion_factor_actual: row.conversion_factor || 1,
      nuevo_uom: nuevoUom, supplier: props.form.supplier || props.doc.supplier,
      company: props.doc.company, costeo: props.doc.costeo, conversion_rate: tipoCambioVigente(),
    });
    row.qty = r.qty;
    row.conversion_factor = r.conversion_factor;
    if (r.rate !== null && r.rate !== undefined && filaTienePrecio(row)) row.rate = r.rate;
  } catch { /* si falla la vista previa, se recalcula igual de bien al Guardar */ }
}
async function onUomChange(row, nuevoUom) {
  if (!nuevoUom || nuevoUom === row.uom) { row.uom = nuevoUom; return; }
  await aplicarPreviewUom(row, nuevoUom);
}
function filaTienePrecio(row) { return row.has_rate !== false; }

// Cambiar de proveedor recalcula el precio sugerido de TODAS las líneas (la
// cantidad no depende del proveedor, solo el precio) -- misma razón que arriba.
async function onSupplierChange(nuevoSupplier) {
  props.form.supplier = nuevoSupplier;
  if (!nuevoSupplier) return;
  for (const row of props.items) {
    if (!filaTienePrecio(row)) continue;
    try {
      const r = await call("costeo_yelke.api.costeo_api.preview_conversion_uom_oc", {
        item_code: row.item_code, qty: row.qty, conversion_factor_actual: row.conversion_factor || 1,
        nuevo_uom: row.uom, supplier: nuevoSupplier, company: props.doc.company, costeo: props.doc.costeo,
        conversion_rate: tipoCambioVigente(),
      });
      if (r.rate !== null && r.rate !== undefined) row.rate = r.rate;
    } catch { /* se recalcula igual de bien al Guardar */ }
  }
}

// Abre el modal de UDM del artículo sin salir de la orden -- desde el botón "UDM y
// múltiplos…" de la línea o desde "+ Agregar múltiplo de compra" del selector de UDM
// (ver LinkInput extra-action-label). Sirve para dar de alta una conversión que se le
// haya pasado al artículo, corregir el factor de una existente o marcar el check de
// "se compra en paquete completo" -- el que les falta a los artículos dados de alta
// antes de que ese check existiera. Al guardar, la línea se recalcula.
const multiploModal = reactive({ open: false, itemCode: "", row: null });
function abrirMultiploCompra(row) {
  multiploModal.itemCode = row.item_code;
  multiploModal.row = row;
  multiploModal.open = true;
}
function onMultiploGuardado(nuevaUom) {
  cargarUomsItem(multiploModal.itemCode, true); // refresca la lista con la recién agregada
  // Siempre recalcula, aunque la fila ya estuviera en esta misma UDM -- lo que
  // cambió es el FACTOR del múltiplo (ej. el usuario lo corrigió), no el nombre
  // de la UDM, así que el atajo de onUomChange no debe aplicar aquí.
  // `nuevaUom` viene vacía cuando solo se corrigieron factores o checks: entonces la
  // línea se queda en su UDM y se recalcula contra el factor ya corregido.
  if (multiploModal.row) aplicarPreviewUom(multiploModal.row, nuevaUom || multiploModal.row.uom);
  multiploModal.open = false;
}
</script>
