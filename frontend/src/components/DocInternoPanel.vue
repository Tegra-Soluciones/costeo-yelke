<!--
  Documento INTERNO entre compañías (compra con otra razón social,
  api/compra_intercompania.py): remisión interna, recibo interno o factura de venta
  interna. Muestra de qué compañía a cuál va, los renglones y totales. En la remisión
  en borrador se puede ajustar el precio de cada renglón (al costo por defecto). La
  factura de venta lleva su PDF/XML. La aprobación la pinta FranjaAprobacion afuera.
-->
<template>
  <div v-if="doc" class="space-y-3">
    <div class="flex flex-wrap items-baseline gap-x-6 gap-y-1 text-[12.5px]">
      <span><span class="text-ink-light">De</span> <b class="text-ink">{{ doc.de }}</b> <span class="text-ink-light">a</span> <b class="text-ink">{{ doc.a }}</b></span>
      <span v-if="doc.oc_origen" class="text-ink-muted">OC {{ doc.oc_origen }}</span>
      <span v-if="doc.lote_origen" class="text-ink-muted">{{ doc.lote_origen }}</span>
      <span v-if="doc.referencia" class="text-ink-muted">ref. {{ doc.referencia }}</span>
    </div>
    <p class="text-[11.5px] text-ink-light">Venta interna al costo de la orden de compra, sin flete. Solo es registro: el material físicamente va a donde dice la orden.</p>

    <div class="grid grid-cols-2 gap-3 max-w-md">
      <div>
        <label class="field-label">Fecha</label>
        <input v-if="!validado" v-model="fecha" type="date" class="field-input" />
        <div v-else class="field-input bg-surface-raised/60">{{ doc.posting_date }}</div>
      </div>
    </div>

    <table class="w-full text-sm">
      <thead><tr class="text-left text-xs font-semibold text-ink-light border-b border-surface-border">
        <th class="py-2">Material</th><th class="py-2 text-right w-28">Cantidad</th>
        <th class="py-2 text-right w-32">Precio</th><th class="py-2 text-right w-32">Importe</th>
      </tr></thead>
      <tbody>
        <tr v-for="it in filas" :key="it.name" class="border-b border-surface-border/60">
          <td class="py-1.5 pr-2"><span class="text-ink">{{ it.item_name }}</span><span class="block font-mono text-[11px] text-ink-light">{{ it.item_code }}<template v-if="it.warehouse"> · {{ it.warehouse }}</template></span></td>
          <td class="py-1.5 pr-2 text-right tabular-nums">{{ num(it.qty) }} {{ (it.uom || '').split(' - ').pop() }}</td>
          <td class="py-1.5 pr-2 text-right">
            <input v-if="doc.edita_precio" v-model.number="it.rate" type="number" min="0" step="0.01" class="field-input text-right" />
            <span v-else class="tabular-nums">{{ dinero(it.rate) }}</span>
          </td>
          <td class="py-1.5 pr-2 text-right tabular-nums">{{ dinero((Number(it.qty) || 0) * (Number(it.rate) || 0)) }}</td>
        </tr>
      </tbody>
      <tfoot class="text-[12.5px]">
        <tr><td colspan="3" class="pt-2 pr-2 text-right text-ink-muted">Subtotal</td><td class="pt-2 pr-2 text-right tabular-nums">{{ dinero(doc.net_total) }}</td></tr>
        <tr><td colspan="3" class="py-1 pr-2 text-right text-ink-muted">IVA</td><td class="py-1 pr-2 text-right tabular-nums">{{ dinero(doc.total_taxes_and_charges) }}</td></tr>
        <tr class="border-t border-surface-border"><td colspan="3" class="pt-1.5 pr-2 text-right font-semibold text-ink">Total</td><td class="pt-1.5 pr-2 text-right tabular-nums font-semibold text-ink">{{ dinero(doc.grand_total) }}</td></tr>
      </tfoot>
    </table>

    <FacturaArchivos
      v-if="doc.doctype === 'Sales Invoice'" doctype="Sales Invoice" :docname="doc.name"
      v-model:pdf="doc.factura_pdf" v-model:xml="doc.factura_xml" :solo-lectura="validado"
    />
  </div>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import FacturaArchivos from "./FacturaArchivos.vue";
import { call } from "@/utils/frappe.js";

const props = defineProps({
  doc: { type: Object, default: null },
});
const emit = defineEmits(["guardado"]);

const validado = computed(() => Number(props.doc?.docstatus) === 1);
const fecha = ref("");
const filas = ref([]);
watch(() => props.doc, (d) => {
  fecha.value = d?.posting_date || "";
  filas.value = (d?.items || []).map((i) => ({ ...i }));
}, { immediate: true });

const num = (v) => new Intl.NumberFormat("es-MX", { maximumFractionDigits: 3 }).format(Number(v) || 0);
const dinero = (v) => new Intl.NumberFormat("es-MX", { style: "currency", currency: props.doc?.currency || "MXN" }).format(Number(v) || 0);

/** Lo llama el pie del panel («Guardar» y antes de enviar o validar). */
async function guardar() {
  if (!props.doc || validado.value) return props.doc;
  const r = await call("costeo_yelke.api.compra_intercompania.guardar_documento_interno", {
    doctype: props.doc.doctype, name: props.doc.name, posting_date: fecha.value || null,
    items: props.doc.edita_precio ? JSON.stringify(filas.value.map((f) => ({ name: f.name, rate: f.rate }))) : null,
  });
  emit("guardado", r);
  return r;
}
defineExpose({ guardar });
</script>
