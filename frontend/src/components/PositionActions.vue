<script setup lang="ts">
import { computed, onDeactivated, ref, watch } from "vue";
import { api, ApiError } from "@/api/client";
import { useAsyncAction } from "@/composables/useAsyncAction";
import { useI18n } from "@/i18n";
import { useBoardStore } from "@/stores/board";
import { useDataCacheStore } from "@/stores/dataCache";
import { useUiStore } from "@/stores/ui";
import type { PositionAction, PositionActionAccount, PositionActionTarget } from "@/types/ui";
import { finiteNumber, formatPrice, formatQty } from "@/utils/format";
import { normalizeSide, sideLabel } from "@/utils/status";
import BaseModal from "./BaseModal.vue";
import EnvBadge from "./EnvBadge.vue";

const props = defineProps<{ refreshDetail?: () => Promise<unknown> }>();
const { t } = useI18n();
const ui = useUiStore();
const cache = useDataCacheStore();
const board = useBoardStore();
const { pending, error, run } = useAsyncAction();
const selection = ref<{ kind: PositionAction; account: PositionActionAccount; position: PositionActionTarget; side: "long" | "short" } | null>(null);
const tp = ref("");
const sl = ref("");
const validation = ref("");
const reference = computed(() => {
  const current = finiteNumber(selection.value?.position.curPx);
  if (current != null && current > 0) return { value: current, label: t("board.mark") };
  const entry = finiteNumber(selection.value?.position.avgPx);
  return entry != null && entry > 0 ? { value: entry, label: t("board.entry") } : null;
});

function open(kind: PositionAction, account: PositionActionAccount, position: PositionActionTarget) {
  const logicalSide = normalizeSide(position.posSide, position.qty);
  const quantity = finiteNumber(position.qty);
  if (pending.value || !position.instId || !quantity || logicalSide === "UNKNOWN") return;
  selection.value = {
    kind, side: logicalSide === "LONG" ? "long" : "short",
    account: { id: account.id, name: account.name, environment: account.environment },
    position: { instId: position.instId, symbol: position.symbol, posSide: position.posSide, qty: Math.abs(quantity),
      curPx: position.curPx, avgPx: position.avgPx, ownership: position.ownership },
  };
  tp.value = "";
  sl.value = "";
  error.value = "";
  validation.value = "";
}

function close() { if (!pending.value) selection.value = null; }
onDeactivated(() => { selection.value = null; });
watch(() => ui.sessionGeneration, () => { selection.value = null; });

function validPrice(value: string) {
  return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(value) && Number.isFinite(Number(value)) && Number(value) > 0;
}

async function submit() {
  const target = selection.value;
  if (!target || pending.value) return;
  const tpPx = tp.value.trim();
  const slPx = sl.value.trim();
  const payload = { instId: target.position.instId, posSide: target.side };
  validation.value = "";
  error.value = "";
  if (target.kind === "tp-sl") {
    if (!tpPx && !slPx) validation.value = t("positionAction.priceRequired");
    else if ((tpPx && !validPrice(tpPx)) || (slPx && !validPrice(slPx))) validation.value = t("positionAction.positivePrice");
    else if (reference.value) {
      const mark = reference.value.value;
      const isLong = target.side === "long";
      if ((tpPx && (isLong ? Number(tpPx) <= mark : Number(tpPx) >= mark)) ||
          (slPx && (isLong ? Number(slPx) >= mark : Number(slPx) <= mark))) validation.value = t("positionAction.direction");
    }
    if (validation.value) return;
  }
  const generation = ui.sessionGeneration;
  const result = await run(async () => {
    const response = await api.post<{ refreshed: boolean }>(`/api/accounts/${target.account.id}/positions/${target.kind}`,
      target.kind === "close" ? payload : { ...payload, tpPx: tpPx || undefined, slPx: slPx || undefined });
    if (generation === ui.sessionGeneration) {
      await Promise.allSettled([cache.fetchAccounts(true), board.refresh(true), props.refreshDetail?.()]);
    }
    return response;
  }, { success: false, onError: cause => {
    if (cause instanceof ApiError && (cause.status === 408 || cause.status === 0 || cause.status === 500)) {
      error.value = t("positionAction.verifyBeforeRetry");
    }
  } });
  if (!result.ok || generation !== ui.sessionGeneration) return;
  selection.value = null;
  ui.toast(t(target.kind === "close" ? "positionAction.closeSubmitted" : "positionAction.tpSlSubmitted"));
  if (!result.value.refreshed) ui.toast(t("positionAction.refreshPending"), "warning");
}
</script>

<template>
  <slot :open="open" :busy="pending" />
  <BaseModal :open="!!selection" :title="t(selection?.kind === 'close' ? 'positionAction.close' : 'positionAction.tpSl')" :busy="pending" @close="close">
    <form v-if="selection" class="space-y-4" @submit.prevent="submit">
      <div class="space-y-2 rounded-xl border border-warning/35 bg-warning/10 p-3.5 text-sm">
        <div class="flex flex-wrap items-center gap-2">
          <strong class="break-all">{{ selection.account.name ?? t("common.unknown") }}</strong>
          <EnvBadge :environment="selection.account.environment" />
        </div>
        <p>{{ selection.position.symbol || selection.position.instId }} · {{ sideLabel(selection.side) }} · {{ t("common.quantity") }}: {{ formatQty(selection.position.qty) }}</p>
        <p>{{ t(selection.kind === "close" ? "positionAction.closeHint" : "positionAction.tpSlHint") }}</p>
        <template v-if="selection.position.ownership">
          <p>{{ t("positionAction.ownership", { ownership: t(`accountDetail.pos.ownership.${selection.position.ownership}`) }) }}</p>
          <p v-if="selection.position.ownership !== 'manual'" class="text-warning">{{ t("positionAction.reconciliation") }}</p>
        </template>
      </div>
      <div v-if="selection.kind === 'tp-sl'" class="grid gap-2 sm:grid-cols-2">
        <p v-if="reference" class="text-sm text-muted sm:col-span-2">{{ t("positionAction.reference", { source: reference.label, price: formatPrice(reference.value) }) }}</p>
        <label class="field-label">{{ t("positionAction.takeProfit") }}<input v-model="tp" name="tpPx" class="form-input mt-1" inputmode="decimal" maxlength="40" :disabled="pending" /></label>
        <label class="field-label">{{ t("positionAction.stopLoss") }}<input v-model="sl" name="slPx" class="form-input mt-1" inputmode="decimal" maxlength="40" :disabled="pending" /></label>
      </div>
      <p v-if="validation || error" class="error-banner" role="alert">{{ validation || error }}</p>
      <footer class="flex flex-wrap justify-end gap-2.5">
        <button type="button" class="button-secondary" :disabled="pending" @click="close">{{ t("common.cancel") }}</button>
        <button type="submit" :class="selection.kind === 'close' ? 'button-danger' : 'button-primary'" :disabled="pending">{{ t(pending ? "common.working" : "common.confirm") }}</button>
      </footer>
    </form>
  </BaseModal>
</template>
