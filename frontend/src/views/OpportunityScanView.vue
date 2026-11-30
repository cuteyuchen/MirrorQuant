<script setup lang="ts">
import { computed, onActivated, onMounted, ref } from "vue";
import { RefreshCw, Radar, Save, Send } from "lucide-vue-next";
import { api, isCancelled } from "@/api/client";
import { useAsyncAction } from "@/composables/useAsyncAction";
import { useAuthStore } from "@/stores/auth";
import { useI18n } from "@/i18n";
import type {
  OpportunityAISettings, OpportunityExperienceRule, OpportunityScan, OpportunityScanHistory, OpportunitySignal,
} from "@/types/api";
import { errorMessage, reasonText } from "@/utils/errors";
import { formatDateTime, formatPct, formatPrice, formatUsd } from "@/utils/format";
import PageHeader from "@/components/PageHeader.vue";
import ErrorState from "@/components/ErrorState.vue";
import EmptyState from "@/components/EmptyState.vue";
import LoadingSkeleton from "@/components/LoadingSkeleton.vue";
import StatusBadge from "@/components/StatusBadge.vue";

defineOptions({ name: "OpportunityScanView" });
const { t } = useI18n();
const auth = useAuthStore();
const isAdmin = computed(() => auth.user?.role === "admin");
const { pending, error, run } = useAsyncAction();
const latest = ref<OpportunityScan | null>(null);
const history = ref<OpportunityScanHistory[]>([]);
const rules = ref<OpportunityExperienceRule[]>([]);
const settings = ref<OpportunityAISettings | null>(null);
const loading = ref(false);
const loadError = ref("");
const scanError = ref("");
const testResult = ref("");
const ruleBusy = ref<number | null>(null);
const showAll = ref(false);
let sequence = 0;
const form = ref({ enabled: false, baseUrl: "", model: "", apiKey: "", maxSymbols: 8, timeoutSec: 20 });

const summary = computed(() => t("opp.summary"));
const visibleSignals = computed(() => {
  const signals = latest.value?.signals ?? [];
  return showAll.value ? signals : signals.filter(signal => signal.category !== "excluded");
});
const statusState = (status: string | null | undefined) => status === "ok" ? "healthy" : status === "failed" ? "error" : status === "partial" ? "warning" : "unknown";
const categoryState = (category: string) => category === "long_ready" || category === "short_ready" ? "healthy"
  : category === "excluded" ? "unknown" : "warning";
const aiState = (status: string) => status === "ok" ? "healthy" : status === "unavailable" || status === "rejected" ? "warning" : "unknown";
function applySettings(value: OpportunityAISettings) {
  settings.value = value;
  form.value = {
    enabled: value.enabled, baseUrl: value.baseUrl || "", model: value.model || "",
    apiKey: "", maxSymbols: value.maxSymbols, timeoutSec: value.timeoutSec,
  };
}
async function load(force = true) {
  const request = ++sequence;
  loading.value = true; loadError.value = "";
  try {
    const [latestRes, historyRes, rulesRes, settingsRes] = await Promise.all([
      api.get<{ item: OpportunityScan | null }>("/api/opportunity-scan/latest"),
      api.get<{ items: OpportunityScanHistory[] }>("/api/opportunity-scan/history?limit=30"),
      api.get<{ items: OpportunityExperienceRule[] }>("/api/opportunity-scan/experience-rules"),
      isAdmin.value
        ? api.get<{ item: OpportunityAISettings }>("/api/opportunity-scan/ai-settings").catch(() => null)
        : Promise.resolve(null),
    ]);
    if (request !== sequence) return;
    latest.value = latestRes.item;
    history.value = historyRes.items || [];
    rules.value = rulesRes.items || [];
    if (settingsRes) applySettings(settingsRes.item);
  } catch (cause: unknown) {
    if (request === sequence && !isCancelled(cause)) loadError.value = `${t("opp.loadError")}: ${errorMessage(cause)}`;
  } finally {
    if (request === sequence) loading.value = false;
  }
}
async function scanNow() {
  scanError.value = "";
  const result = await run(() => api.post<{ item: OpportunityScan }>("/api/opportunity-scan/run"), { success: false });
  if (result.ok) {
    latest.value = result.value.item;
    await load(false);
  } else {
    scanError.value = error.value;
  }
}
async function saveAI() {
  const payload = {
    enabled: form.value.enabled, baseUrl: form.value.baseUrl, model: form.value.model,
    maxSymbols: form.value.maxSymbols, timeoutSec: form.value.timeoutSec,
    ...(form.value.apiKey ? { apiKey: form.value.apiKey } : {}),
  };
  const result = await run(() => api.put<{ item: OpportunityAISettings }>("/api/opportunity-scan/ai-settings", payload));
  if (result.ok) { applySettings(result.value.item); testResult.value = t("opp.aiSaved"); }
}
async function testAI() {
  testResult.value = "";
  const result = await run(() => api.post<{ ok: boolean }>("/api/opportunity-scan/ai-settings/test"), { success: false });
  testResult.value = result.ok ? t("opp.testOk") : error.value;
}
async function setRule(rule: OpportunityExperienceRule, status: OpportunityExperienceRule["status"]) {
  ruleBusy.value = rule.id;
  try {
    await api.put(`/api/opportunity-scan/experience-rules/${rule.id}`, { status });
    rule.status = status;
  } finally { ruleBusy.value = null; }
}
function planNumber(value: number | null, kind: "price" | "usd" | "rr" = "price") {
  if (value == null) return "—";
  if (kind === "usd") return formatUsd(value);
  if (kind === "rr") return value.toFixed(2);
  return formatPrice(value);
}
function confidence(value: number | null) { return value == null ? "—" : formatPct(value * 100, 0, false); }
function qualityTone(quality: string) { return quality === "suspect" ? "text-warning" : quality === "error" ? "text-danger" : "text-muted"; }
onMounted(() => { void load(); });
onActivated(() => { void load(false); });
</script>
<template>
  <div class="space-y-4">
    <PageHeader :title="t('opp.title')" :summary="summary">
      <template #actions>
        <button type="button" class="icon-button" :disabled="loading || pending" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="load()"><RefreshCw :size="18" :class="{ 'animate-spin': loading }" /></button>
        <button type="button" class="button-primary" :disabled="pending" @click="scanNow"><Radar :size="17" />{{ t(pending ? "opp.scanning" : "opp.scanNow") }}</button>
      </template>
    </PageHeader>
    <p v-if="scanError" class="error-banner" role="alert">{{ t("opp.runError") }}: {{ scanError }}</p>
    <ErrorState v-if="loadError" :message="loadError" :busy="loading" @retry="load()" />
    <LoadingSkeleton v-if="loading && !latest" />
    <template v-else>
      <section class="rounded-xl border border-border/60 bg-surface/60 p-3.5 sm:p-4" aria-labelledby="opp-latest-heading">
        <div class="flex flex-wrap items-center gap-2">
          <h2 id="opp-latest-heading" class="section-title">{{ t("opp.latest") }}</h2>
          <StatusBadge v-if="latest" :state="statusState(latest.status)" />
          <span v-if="latest" class="text-xs text-muted">{{ formatDateTime(latest.createdAt) }} · {{ t(`opp.trigger.${latest.trigger}`) }}</span>
          <span v-else class="text-xs text-muted">{{ t("opp.never") }}</span>
          <span v-if="latest" class="ml-auto text-xs text-muted">{{ t("opp.readyCount") }}: <strong class="text-foreground">{{ latest.summary.ready ?? 0 }}</strong></span>
        </div>
        <div v-if="latest" class="mt-3 grid gap-2 text-xs sm:grid-cols-4">
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.equity") }} <strong class="ml-1 tabular-nums">{{ formatUsd(latest.summary.equity ?? null) }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.aiStatus.label") }} <strong class="ml-1">{{ t(`opp.aiStatus.${latest.summary.aiStatus ?? "disabled"}`) }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.quality.suspect") }} <strong class="ml-1 tabular-nums">{{ latest.summary.suspect ?? 0 }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.quality.error") }} <strong class="ml-1 tabular-nums">{{ latest.summary.errors ?? 0 }}</strong></p>
        </div>
        <p v-if="latest?.error" class="mt-2 text-xs text-danger">{{ reasonText(latest.error) }}</p>
      </section>

      <section class="space-y-3" aria-labelledby="opp-signals-heading">
        <div class="flex flex-wrap items-center gap-2">
          <h2 id="opp-signals-heading" class="section-title">{{ t("opp.signals") }}</h2>
          <label class="ml-auto flex min-h-8 items-center gap-1.5 text-xs text-muted"><input v-model="showAll" type="checkbox" role="switch" />{{ t("opp.showAll") }}</label>
        </div>
        <EmptyState v-if="latest && !visibleSignals.length" :title="t('opp.noSignals')" />
        <div v-else class="grid gap-3 lg:grid-cols-2">
          <article v-for="signal in visibleSignals" :key="signal.id" class="space-y-3 rounded-xl border border-border/60 bg-surface/70 p-3.5">
            <div class="flex flex-wrap items-start gap-2">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <h3 class="text-base font-bold">{{ signal.symbol }}</h3>
                  <span class="pill">{{ signal.assetClass === "EQUITY" ? "EQUITY" : "COIN" }}</span>
                  <StatusBadge :state="categoryState(signal.category)" />
                </div>
                <p class="mt-0.5 text-xs text-muted">{{ t(`opp.category.${signal.category}`) }} · {{ t(`opp.direction.${signal.direction}`) }} · {{ t("opp.confidence") }} {{ confidence(signal.confidence) }}</p>
              </div>
              <span class="text-xs font-semibold" :class="qualityTone(signal.dataQuality)">{{ t(`opp.quality.${signal.dataQuality}`) }}</span>
            </div>
            <dl class="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.trigger") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.triggerPrice) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.stop") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.stopPrice) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.target1") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.target1) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.target2") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.target2) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.rr") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.rr, "rr") }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.notional") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.suggestedNotional, "usd") }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.worstLoss") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.worstLoss, "usd") }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.price") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.price) }}</dd></div>
            </dl>
            <p v-if="signal.dataQuality === 'error' && signal.price == null" class="rounded-lg border border-danger/20 bg-danger/5 px-2.5 py-2 text-xs text-danger">{{ t("opp.dataMissing") }}</p>
            <div v-if="signal.correlationHint" class="rounded-lg border border-warning/20 bg-warning/5 px-2.5 py-2 text-xs text-warning">{{ t("opp.correlation") }}: {{ signal.correlationHint }}</div>
            <div v-if="signal.reasons.length" class="text-xs"><p class="font-semibold text-muted">{{ t("opp.reasons") }}</p><ul class="mt-1 list-disc space-y-0.5 pl-4 text-muted"><li v-for="reason in signal.reasons" :key="reason">{{ reasonText(reason) }}</li></ul></div>
            <div class="rounded-lg border border-border/50 bg-background/30 px-2.5 py-2 text-xs">
              <p class="flex flex-wrap items-center gap-2 font-semibold"><span>{{ t("opp.ai") }}</span><StatusBadge :state="aiState(signal.aiStatus)" /><span class="text-muted">{{ t(`opp.aiStatus.${signal.aiStatus}`) }}</span></p>
              <template v-if="signal.ai">
                <p class="mt-1">{{ t(`opp.direction.${signal.ai.direction}`) }} · {{ t("opp.confidence") }} {{ confidence(signal.ai.confidence) }}</p>
                <p v-for="reason in signal.ai.reasons" :key="`ai-${reason}`" class="mt-0.5 text-muted">{{ reason }}</p>
                <p v-if="signal.ai.invalidations.length" class="mt-1 text-muted">{{ t("opp.invalidations") }}: {{ signal.ai.invalidations.join("；") }}</p>
                <p v-if="signal.ai.riskNotes.length" class="mt-0.5 text-warning">{{ t("opp.riskNotes") }}: {{ signal.ai.riskNotes.join("；") }}</p>
              </template>
              <p v-else class="mt-1 text-muted">{{ signal.aiStatus === "unavailable" ? t("opp.aiUnavailable") : signal.aiStatus === "rejected" ? t("opp.aiRejected") : signal.aiStatus === "disabled" ? t("opp.aiDisabled") : t("opp.aiNone") }}</p>
            </div>
          </article>
        </div>
      </section>

      <section class="grid gap-3 lg:grid-cols-2">
        <div class="rounded-xl border border-border/60 bg-surface/60 p-3.5">
          <h2 class="section-title">{{ t("opp.history") }}</h2>
          <EmptyState v-if="!history.length" :title="t('opp.noHistory')" />
          <ul v-else class="mt-2 divide-y divide-border/40 text-sm">
            <li v-for="row in history" :key="row.id" class="flex flex-wrap items-center gap-2 py-2">
              <StatusBadge :state="statusState(row.status)" />
              <span class="text-xs text-muted">{{ formatDateTime(row.createdAt) }} · {{ t(`opp.trigger.${row.trigger}`) }}</span>
              <span class="ml-auto text-xs tabular-nums">{{ t("opp.readyCount") }} {{ row.summary.ready ?? 0 }} / {{ row.summary.total ?? 0 }}</span>
              <p v-if="row.error" class="w-full text-xs text-danger">{{ reasonText(row.error) }}</p>
            </li>
          </ul>
        </div>
        <div class="rounded-xl border border-border/60 bg-surface/60 p-3.5">
          <h2 class="section-title">{{ t("opp.rules") }}</h2>
          <p class="mt-1 text-xs text-muted">{{ t("opp.rulesHint") }}</p>
          <EmptyState v-if="!rules.length" :title="t('opp.rulesEmpty')" />
          <ul v-else class="mt-2 space-y-2">
            <li v-for="rule in rules" :key="rule.id" class="rounded-lg border border-border/50 bg-background/30 px-2.5 py-2">
              <p class="text-sm">{{ rule.text }}</p>
              <div class="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
                <StatusBadge :state="rule.status === 'active' ? 'healthy' : rule.status === 'retired' ? 'error' : 'warning'" />
                <span class="text-muted">{{ t(`opp.rule.${rule.status}`) }}</span>
                <button v-if="rule.status !== 'active'" type="button" class="button-secondary ml-auto min-h-8 px-2 py-1 text-xs" :disabled="ruleBusy === rule.id" @click="setRule(rule, 'active')">{{ t("opp.activate") }}</button>
                <button v-else type="button" class="button-secondary ml-auto min-h-8 px-2 py-1 text-xs" :disabled="ruleBusy === rule.id" @click="setRule(rule, 'retired')">{{ t("opp.retire") }}</button>
              </div>
            </li>
          </ul>
        </div>
      </section>

      <section v-if="settings" class="rounded-xl border border-border/60 bg-surface/60 p-3.5 sm:p-4" aria-labelledby="opp-ai-heading">
        <div class="flex flex-wrap items-center gap-2">
          <h2 id="opp-ai-heading" class="section-title">{{ t("opp.aiSettings") }}</h2>
          <span v-if="settings.apiKeyConfigured" class="pill">{{ settings.apiKeyMasked }}</span>
        </div>
        <form class="mt-3 grid gap-3 sm:grid-cols-2" @submit.prevent="saveAI">
          <label class="flex min-h-10 items-center gap-2 text-sm"><input v-model="form.enabled" type="checkbox" role="switch" />{{ t("opp.aiEnabled") }}</label>
          <label class="field-label">{{ t("opp.maxSymbols") }}<input v-model.number="form.maxSymbols" type="number" min="1" max="30" class="form-input mt-1" /></label>
          <label class="field-label sm:col-span-2">{{ t("opp.baseUrl") }}<input v-model.trim="form.baseUrl" type="url" maxlength="500" class="form-input mt-1" placeholder="https://api.example.com/v1" /></label>
          <label class="field-label">{{ t("opp.model") }}<input v-model.trim="form.model" maxlength="160" class="form-input mt-1" /></label>
          <label class="field-label">{{ t("opp.timeout") }}<input v-model.number="form.timeoutSec" type="number" min="3" max="120" class="form-input mt-1" /></label>
          <label class="field-label sm:col-span-2">{{ t("opp.apiKey") }}<input v-model="form.apiKey" type="password" autocomplete="new-password" maxlength="512" class="form-input mt-1" :placeholder="settings.apiKeyMasked || ''" /><span class="mt-1 block text-xs text-muted">{{ t("opp.apiKeyHint") }}</span></label>
          <p v-if="error" class="error-banner sm:col-span-2" role="alert">{{ error }}</p>
          <p v-if="testResult" class="text-xs text-muted sm:col-span-2" role="status">{{ testResult }}</p>
          <div class="flex flex-wrap gap-2 sm:col-span-2">
            <button type="submit" class="button-primary" :disabled="pending"><Save :size="16" />{{ t("opp.saveAI") }}</button>
            <button type="button" class="button-secondary" :disabled="pending" @click="testAI"><Send :size="16" />{{ t("opp.testConnection") }}</button>
          </div>
        </form>
      </section>
    </template>
  </div>
</template>
