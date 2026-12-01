<script setup lang="ts">
import { computed, onActivated, onMounted, ref } from "vue";
import { ChevronDown, ChevronRight, RefreshCw, Radar, Save, Send } from "lucide-vue-next";
import { api, isCancelled } from "@/api/client";
import { useAsyncAction } from "@/composables/useAsyncAction";
import { useAuthStore } from "@/stores/auth";
import { useI18n } from "@/i18n";
import type {
  OpportunityAISettings, OpportunityExperienceRule, OpportunityScan, OpportunityScanHistory, OpportunitySignal,
} from "@/types/api";
import { errorMessage, reasonText } from "@/utils/errors";
import { formatDateTime, formatPct, formatPrice, formatQty, formatUsd } from "@/utils/format";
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
const showMoreSymbols = ref(false);
let sequence = 0;
const form = ref({ enabled: false, baseUrl: "", model: "", apiKey: "", maxSymbols: 8, timeoutSec: 20 });

const summary = computed(() => t("opp.summary"));
const opportunitySignals = computed(() => {
  const signals = latest.value?.signals ?? [];
  return signals
    .filter(signal => signal.isOpportunity)
    .slice()
    .sort((a, b) => (b.executionScore ?? 0) - (a.executionScore ?? 0) || (b.confidence ?? 0) - (a.confidence ?? 0));
});
const moreSignals = computed(() => {
  const signals = latest.value?.signals ?? [];
  return signals
    .filter(signal => !signal.isOpportunity)
    .slice()
    .sort((a, b) => (b.executionScore ?? 0) - (a.executionScore ?? 0) || (b.confidence ?? 0) - (a.confidence ?? 0));
});
const anomalousSignals = computed(() => {
  const signals = latest.value?.signals ?? [];
  return signals.filter(signal => (signal.dataReliability ?? 100) < 100 || (signal.dataIssues?.length ?? 0) > 0);
});
const scanPool = computed(() => ({
  coin: latest.value?.summary.pool?.coin ?? 5,
  equity: latest.value?.summary.pool?.equity ?? 10,
}));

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
function executionScore(signal: OpportunitySignal) {
  const raw = signal.executionScore ?? 0;
  return Math.max(0, Math.min(100, Math.round(raw)));
}
function scoreBarTone(score: number) {
  return score >= 70 ? "bg-success" : score >= 40 ? "bg-warning" : "bg-muted";
}
function scoreTextTone(score: number) {
  return score >= 70 ? "text-success" : score >= 40 ? "text-warning" : "text-muted";
}
function dataReliability(signal: OpportunitySignal) {
  const raw = signal.dataReliability ?? 100;
  return Math.max(0, Math.min(100, Math.round(raw)));
}
function reliabilityTone(reliability: number) {
  return reliability < 60 ? "text-danger" : reliability < 100 ? "text-warning" : "text-success";
}
function qualityTone(quality: string) {
  return quality === "suspect" ? "text-warning" : quality === "error" ? "text-danger" : "text-muted";
}
function directionLabel(direction: string) {
  return direction === "long" ? t("opp.direction.long") : direction === "short" ? t("opp.direction.short") : t("opp.direction.neutral");
}
function biasLabel(bias: string | null | undefined) {
  return bias === "up" ? t("opp.bias.up") : bias === "down" ? t("opp.bias.down") : t("opp.bias.neutral");
}
function formatRsi(value: number | null | undefined) { return value == null ? "—" : value.toFixed(1); }
function formatRatio(value: number | null | undefined) { return value == null ? "—" : `${value.toFixed(2)}x`; }
function formatFunding(value: number | null | undefined) { return value == null ? "—" : formatPct(value * 100, 4, true); }
function sentimentTone(score: number | null | undefined) {
  if (score == null) return "text-muted";
  if (score >= 55) return "text-warning";
  if (score >= 20) return "text-success";
  if (score <= -20) return "text-danger";
  return "text-muted";
}
function aiVerdict(signal: OpportunitySignal): { state: string; text: string } {
  if (signal.ai && signal.aiStatus === "ok") {
    const aligned = signal.ai.direction === signal.direction;
    return { state: aligned ? "healthy" : "warning", text: t(aligned ? "opp.aiMatch" : "opp.aiConflict") };
  }
  if (signal.aiStatus === "not_reviewed") return { state: "unknown", text: t("opp.aiNotReviewed") };
  if (signal.aiStatus === "unavailable") return { state: "warning", text: t("opp.aiUnavailable") };
  if (signal.aiStatus === "rejected") return { state: "warning", text: t("opp.aiRejected") };
  if (signal.aiStatus === "disabled") return { state: "unknown", text: t("opp.aiDisabled") };
  return { state: "unknown", text: t("opp.aiNone") };
}
function primaryReason(signal: OpportunitySignal) {
  return signal.reasons.length ? reasonText(signal.reasons[0]) : "—";
}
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
          <span v-if="latest" class="pill ml-auto text-xs">{{ t("opp.scanScope") }}: {{ t("opp.poolRange", scanPool) }}</span>
        </div>
        <div v-if="latest" class="mt-3 grid gap-2 text-xs sm:grid-cols-3 lg:grid-cols-6">
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.opportunitiesCount") }} <strong class="ml-1 tabular-nums text-foreground">{{ latest.summary.opportunities ?? opportunitySignals.length }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.readyCount") }} <strong class="ml-1 tabular-nums text-foreground">{{ latest.summary.ready ?? 0 }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.dataIssuesCount") }} <strong class="ml-1 tabular-nums" :class="(latest.summary.dataIssues ?? anomalousSignals.length) > 0 ? 'text-warning' : 'text-foreground'">{{ latest.summary.dataIssues ?? anomalousSignals.length }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.scanScope") }} <strong class="ml-1">{{ t("opp.poolRange", scanPool) }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.equity") }} <strong class="ml-1 tabular-nums">{{ formatUsd(latest.summary.equity ?? null) }}</strong></p>
          <p class="rounded-lg bg-background/40 px-2.5 py-2">{{ t("opp.aiStatus.label") }} <strong class="ml-1">{{ t(`opp.aiStatus.${latest.summary.aiStatus ?? "disabled"}`) }}</strong></p>
        </div>
        <p v-if="latest?.error" class="mt-2 text-xs text-danger">{{ reasonText(latest.error) }}</p>
      </section>

      <section class="space-y-3" aria-labelledby="opp-signals-heading">
        <div class="flex flex-wrap items-center gap-2">
          <h2 id="opp-signals-heading" class="section-title">{{ t("opp.opportunitiesTitle") }}</h2>
          <span v-if="latest" class="pill tabular-nums">{{ opportunitySignals.length }}</span>
        </div>
        <EmptyState v-if="latest && !opportunitySignals.length" :title="t('opp.noOpportunities')" />
        <div v-else class="grid gap-3 lg:grid-cols-2">
          <article v-for="signal in opportunitySignals" :key="signal.id" class="space-y-3 rounded-xl border border-border/60 bg-surface/70 p-3.5">
            <div class="flex flex-wrap items-start justify-between gap-3 border-b border-border/40 pb-3">
              <div class="min-w-0 flex-1 space-y-1.5">
                <div class="flex flex-wrap items-center gap-1.5">
                  <h3 class="text-base font-bold">{{ signal.symbol }}</h3>
                  <span class="pill">{{ signal.assetClass === "EQUITY" ? "EQUITY" : "COIN" }}</span>
                  <StatusBadge :state="categoryState(signal.category)" />
                  <span class="pill font-semibold" :class="signal.category === 'long_ready' || signal.category === 'short_ready' ? 'tone-success' : 'tone-warning'">{{ t(`opp.category.${signal.category}`) }}</span>
                  <span class="pill font-semibold" :class="signal.direction === 'long' ? 'tone-success' : signal.direction === 'short' ? 'tone-danger' : 'tone-neutral'">{{ t("opp.direction") }} · {{ directionLabel(signal.direction) }}</span>
                </div>
                <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                  <span class="font-semibold tabular-nums">{{ t("opp.rr") }} <strong class="font-mono text-foreground">{{ planNumber(signal.rr, "rr") }}</strong></span>
                  <span class="font-semibold tabular-nums" :class="reliabilityTone(dataReliability(signal))">{{ t("opp.dataReliability") }} {{ dataReliability(signal) }}%</span>
                  <span class="text-muted">{{ t("opp.confidence") }} {{ confidence(signal.confidence) }}</span>
                </div>
              </div>
              <div class="shrink-0 text-right">
                <p class="text-[11px] text-muted">{{ t("opp.executionScore") }}</p>
                <p class="font-mono text-2xl font-bold leading-tight tabular-nums" :class="scoreTextTone(executionScore(signal))">{{ executionScore(signal) }}<span class="text-xs font-normal text-muted">/100</span></p>
                <div class="mt-1 h-1.5 w-24 overflow-hidden rounded-full bg-background/70" role="progressbar" :aria-label="t('opp.executionScore')" :aria-valuenow="executionScore(signal)" aria-valuemin="0" aria-valuemax="100">
                  <div class="h-full rounded-full transition-all" :class="scoreBarTone(executionScore(signal))" :style="{ width: `${executionScore(signal)}%` }" />
                </div>
              </div>
            </div>

            <dl class="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ signal.category === "wait_long" || signal.category === "wait_short" ? t("opp.waitPrice") : t("opp.trigger") }}</dt><dd class="font-mono tabular-nums" :class="signal.category === 'wait_long' || signal.category === 'wait_short' ? 'font-semibold text-warning' : ''">{{ planNumber(signal.triggerPrice) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.stop") }}</dt><dd class="font-mono font-bold tabular-nums text-danger">{{ planNumber(signal.stopPrice) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.target1") }}</dt><dd class="font-mono font-bold tabular-nums text-success">{{ planNumber(signal.target1) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.target2") }}</dt><dd class="font-mono font-bold tabular-nums text-success">{{ planNumber(signal.target2) }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.rr") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.rr, "rr") }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.notional") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.suggestedNotional, "usd") }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.worstLoss") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.worstLoss, "usd") }}</dd></div>
              <div class="rounded-lg bg-background/40 px-2 py-1.5"><dt class="text-muted">{{ t("opp.price") }}</dt><dd class="font-mono tabular-nums">{{ planNumber(signal.price) }}</dd></div>
            </dl>
            <p v-if="signal.category === 'wait_long' || signal.category === 'wait_short'" class="rounded-lg border border-warning/40 bg-warning/10 px-2.5 py-1.5 text-xs font-semibold text-warning">{{ t("opp.waitHint") }}</p>

            <div class="grid gap-2 text-xs sm:grid-cols-3">
              <div class="rounded-lg border border-border/50 bg-background/35 p-2.5 space-y-1">
                <p class="font-semibold text-foreground">{{ t("opp.analysisTechnical") }}</p>
                <p class="text-muted">{{ t("opp.bias4h") }}: <strong class="text-foreground">{{ biasLabel(signal.analysis?.technical?.bias_4h) }}</strong> · {{ t("opp.bias1h") }}: <strong class="text-foreground">{{ biasLabel(signal.analysis?.technical?.bias_1h) }}</strong></p>
                <p class="text-muted tabular-nums">{{ t("opp.rsiLabel") }}: 4h {{ formatRsi(signal.analysis?.technical?.rsi_4h) }} / 1h {{ formatRsi(signal.analysis?.technical?.rsi_1h) }}</p>
                <p class="text-muted tabular-nums">{{ t("opp.volumeRatio") }}: {{ formatRatio(signal.analysis?.technical?.volume_ratio_1h) }}</p>
                <p class="text-muted leading-relaxed">{{ signal.analysis?.technical?.summary || "—" }}</p>
              </div>
              <div class="rounded-lg border border-border/50 bg-background/35 p-2.5 space-y-1">
                <p class="font-semibold text-foreground">{{ t("opp.analysisFunding") }}</p>
                <p class="text-muted tabular-nums">{{ t("opp.fundingRate") }}: <strong class="font-mono text-foreground">{{ formatFunding(signal.analysis?.funding?.rate) }}</strong></p>
                <p class="text-muted tabular-nums">{{ t("opp.openInterest") }}: <strong class="font-mono text-foreground">{{ formatQty(signal.analysis?.funding?.open_interest) }}</strong></p>
                <p class="text-muted">{{ t("opp.fundingAssessment") }}: <strong class="text-foreground">{{ signal.analysis?.funding?.assessment || "—" }}</strong></p>
              </div>
              <div class="rounded-lg border border-border/50 bg-background/35 p-2.5 space-y-1">
                <p class="font-semibold text-foreground">{{ t("opp.analysisSentiment") }}</p>
                <p class="tabular-nums font-semibold" :class="sentimentTone(signal.analysis?.sentiment?.score)">{{ t("opp.sentimentScore") }}: {{ signal.analysis?.sentiment?.score ?? 0 }} · {{ signal.analysis?.sentiment?.label || "—" }}</p>
                <p class="text-muted leading-relaxed">{{ signal.analysis?.sentiment?.summary || "—" }}</p>
              </div>
            </div>

            <p v-if="signal.dataQuality === 'error' && signal.price == null" class="rounded-lg border border-danger/20 bg-danger/5 px-2.5 py-2 text-xs text-danger">{{ t("opp.dataMissing") }}</p>
            <div v-if="signal.correlationHint" class="rounded-lg border border-warning/20 bg-warning/5 px-2.5 py-2 text-xs text-warning">{{ t("opp.correlation") }}: {{ signal.correlationHint }}</div>
            <div v-if="signal.reasons.length" class="text-xs"><p class="font-semibold text-muted">{{ t("opp.reasons") }}</p><ul class="mt-1 list-disc space-y-0.5 pl-4 text-muted"><li v-for="reason in signal.reasons" :key="reason">{{ reasonText(reason) }}</li></ul></div>

            <div class="rounded-lg border border-border/50 bg-background/30 px-2.5 py-2 text-xs space-y-1">
              <p class="flex flex-wrap items-center gap-2 font-semibold">
                <span>{{ t("opp.ai") }}</span>
                <StatusBadge :state="aiState(signal.aiStatus)" />
                <span class="text-muted">{{ t(`opp.aiStatus.${signal.aiStatus}`) }}</span>
              </p>
              <p class="font-medium">{{ t("opp.aiVerdict") }}: <span :class="aiVerdict(signal).state === 'healthy' ? 'text-success' : aiVerdict(signal).state === 'warning' ? 'text-warning' : 'text-muted'">{{ aiVerdict(signal).text }}</span></p>
              <template v-if="signal.ai">
                <p class="text-muted">{{ t("opp.aiDirection") }}: <strong class="text-foreground">{{ directionLabel(signal.ai.direction) }}</strong> · {{ t("opp.confidence") }} <strong class="text-foreground tabular-nums">{{ confidence(signal.ai.confidence) }}</strong></p>
                <p v-for="reason in signal.ai.reasons" :key="`ai-${reason}`" class="text-muted">{{ reason }}</p>
                <p v-if="signal.ai.invalidations.length" class="text-muted">{{ t("opp.invalidations") }}: {{ signal.ai.invalidations.join("；") }}</p>
                <p v-if="signal.ai.riskNotes.length" class="text-warning">{{ t("opp.riskNotes") }}: {{ signal.ai.riskNotes.join("；") }}</p>
              </template>
            </div>
          </article>
        </div>
      </section>

      <section v-if="latest" class="rounded-xl border border-border/60 bg-surface/60 p-3.5 sm:p-4" aria-labelledby="opp-anomalies-heading">
        <div class="flex flex-wrap items-center gap-2">
          <h2 id="opp-anomalies-heading" class="section-title">{{ t("opp.dataAnomalies") }}</h2>
          <span class="pill tabular-nums" :class="anomalousSignals.length ? 'tone-warning' : 'tone-success'">{{ anomalousSignals.length }}</span>
        </div>
        <p v-if="!anomalousSignals.length" class="mt-2 text-xs text-muted">{{ t("opp.noDataAnomalies") }}</p>
        <ul v-else class="mt-2.5 space-y-2 text-xs">
          <li v-for="signal in anomalousSignals" :key="`anomaly-${signal.id}`" class="rounded-lg border border-border/50 bg-background/40 px-3 py-2">
            <div class="flex flex-wrap items-center gap-2">
              <strong class="text-sm text-foreground">{{ signal.symbol }}</strong>
              <span class="pill">{{ signal.assetClass === "EQUITY" ? "EQUITY" : "COIN" }}</span>
              <span class="font-semibold tabular-nums" :class="reliabilityTone(dataReliability(signal))">{{ t("opp.dataReliability") }} {{ dataReliability(signal) }}%</span>
              <span class="font-semibold" :class="qualityTone(signal.dataQuality)">{{ t(`opp.quality.${signal.dataQuality}`) }}</span>
            </div>
            <ul class="mt-1.5 list-disc space-y-0.5 pl-4 text-muted">
              <li v-for="issue in (signal.dataIssues.length ? signal.dataIssues : [t('opp.dataQualityIssueFallback')])" :key="issue">{{ reasonText(issue) }}</li>
            </ul>
          </li>
        </ul>
      </section>

      <section v-if="latest" class="rounded-xl border border-border/60 bg-surface/60 p-3.5 sm:p-4" aria-labelledby="opp-more-heading">
        <button type="button" class="flex w-full items-center justify-between gap-2 text-left" :aria-expanded="showMoreSymbols" @click="showMoreSymbols = !showMoreSymbols">
          <span class="flex items-center gap-2">
            <component :is="showMoreSymbols ? ChevronDown : ChevronRight" :size="16" class="text-muted" aria-hidden="true" />
            <h2 id="opp-more-heading" class="section-title">{{ t("opp.moreSymbols") }}</h2>
            <span class="pill tabular-nums">{{ moreSignals.length }}</span>
          </span>
          <span class="text-xs text-muted">{{ t(showMoreSymbols ? "opp.collapse" : "opp.expand") }}</span>
        </button>
        <div v-if="showMoreSymbols" class="mt-3">
          <p v-if="!moreSignals.length" class="text-xs text-muted">{{ t("opp.moreSymbolsEmpty") }}</p>
          <ul v-else class="divide-y divide-border/40 text-xs">
            <li v-for="signal in moreSignals" :key="`more-${signal.id}`" class="flex flex-wrap items-center gap-x-3 gap-y-1 py-2">
              <span class="min-w-[6.5rem] font-semibold text-foreground">{{ signal.symbol }}</span>
              <span class="pill">{{ t(`opp.category.${signal.category}`) }}</span>
              <span class="tabular-nums text-muted">{{ t("opp.executionScore") }} <strong class="font-mono text-foreground">{{ executionScore(signal) }}</strong></span>
              <span class="tabular-nums" :class="reliabilityTone(dataReliability(signal))">{{ t("opp.dataReliability") }} {{ dataReliability(signal) }}%</span>
              <span class="min-w-0 flex-1 text-muted">{{ t("opp.primaryReason") }}: {{ primaryReason(signal) }}</span>
            </li>
          </ul>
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
              <span class="ml-auto text-xs tabular-nums">{{ t("opp.opportunitiesCount") }} {{ row.summary.opportunities ?? 0 }} · {{ t("opp.readyCount") }} {{ row.summary.ready ?? 0 }} / {{ row.summary.total ?? 0 }}</span>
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
