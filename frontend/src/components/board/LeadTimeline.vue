<script setup lang="ts">
import { computed, ref } from "vue";
import { ChevronDown, ChevronUp } from "lucide-vue-next";
import type { BoardAccount, BoardEvent, BoardPosition } from "@/types/api";
import { useI18n } from "@/i18n";
import { useDisplayUnit } from "@/composables/useDisplayUnit";
import { formatClock, formatDateTime, formatPct, formatPrice, formatQty, signedUsd } from "@/utils/format";
import { actionLabel, normalizeSide, pnlClass, sideLabel } from "@/utils/status";
import { reasonText } from "@/utils/errors";
import { coalesceTimelineEvents, type TimelineEvent, type TimelineExecution } from "@/utils/timeline";
import StatusBadge from "@/components/StatusBadge.vue";
import EnvBadge from "@/components/EnvBadge.vue";
const props = withDefaults(defineProps<{
  events: BoardEvent[] | null; positions: BoardPosition[] | null; accounts: BoardAccount[] | null; readOnly?: boolean; unbound?: boolean;
}>(), { readOnly: false, unbound: false });
const { t } = useI18n();
const { unit, sizeText } = useDisplayUnit();
// 移动端默认只展开最近几条，卡片高度不被一整天的动态撑开；桌面端随左侧高度内部滚动查看全部。
const PREVIEW = 5;
const expanded = ref(false);
const sorted = computed<TimelineEvent[]>(() => coalesceTimelineEvents(props.events));
function environment(bindingId: number | null, accountName: string | null) {
  const binding = props.positions?.flatMap(position => position.mine || []).find(mine => mine.bindingId === bindingId);
  return binding?.environment ?? props.accounts?.find(account => account.name === accountName)?.environment ?? null;
}
// 开 / 加 / 减 / 平各用一种色调，扫一眼就能分出今天的动作类型。
function actionTone(action: string | null) {
  const key = action?.toUpperCase();
  return key === "OPEN" ? "tone-accent" : key === "ADD" ? "tone-brand" : key === "REDUCE" ? "tone-warning" : "tone-neutral";
}
function sideClass(side: string | null) {
  const normalized = normalizeSide(side);
  return normalized === "LONG" ? "side-long" : normalized === "SHORT" ? "side-short" : "side-unknown";
}
function executionBadgeState(status: string | null) {
  return status?.toUpperCase() === "PARTIAL" ? "PARTIALLY_FILLED" : status;
}
function eventTimeTitle(event: TimelineEvent): string {
  if (event.startTime != null && event.startTime !== event.time) {
    return `${formatDateTime(event.startTime)} – ${formatDateTime(event.time)}`;
  }
  return formatDateTime(event.time);
}
function eventSizeSummary(event: TimelineEvent): string {
  const base = sizeText(event.qty, null, event.price);
  if (event.mergedCount <= 1) return base;
  if (unit.value === "notional" && event.qty != null) {
    return `${t("board.totalPrefix")} ${formatQty(event.qty)} · ${base}`;
  }
  return `${t("board.totalPrefix")} ${base}`;
}
// 成交确认的 details 是后端对账审计串（含 Intent accounting key），只供执行记录抽屉与日志查账，
// 在动态里原样展示会把卡片撑开；拦截/跳过等原因照常经 reasonText 本地化显示。
function executionDetail(execution: TimelineExecution): string | null {
  const rawList = execution.detailList?.length
    ? execution.detailList
    : execution.details
      ? [execution.details]
      : [];
  const localized: string[] = [];
  for (const raw of rawList) {
    if (!raw || raw.includes("Intent accounting key")) continue;
    const text = reasonText(raw);
    if (text && !localized.includes(text)) localized.push(text);
  }
  return localized.length ? localized.join(" · ") : null;
}
// 每条带单事件紧挨自己的执行结果，保留失败和跳过的详情。
</script>
<template>
  <aside class="min-w-0 xl:flex xl:h-full xl:flex-col">
    <div class="mb-2.5 flex shrink-0 flex-wrap items-center justify-between gap-2">
      <h3 class="eyebrow">{{ t("board.timeline") }}</h3>
      <span v-if="sorted.length" class="pill font-mono tabular-nums">{{ sorted.length }}</span>
    </div>
    <p v-if="readOnly" class="mb-2.5 shrink-0 text-xs text-muted">{{ t("pub.knownEvents") }}</p>
    <p v-if="!sorted.length" class="rounded-xl border border-dashed border-border/60 px-3 py-6 text-center text-xs text-muted">{{ events == null ? t("common.unknown") : t("board.noEvents") }}</p>
    <!-- 桌面端（xl+）高度严格对齐左侧持仓区域，有溢出时内部滚动且允许滚动链传递到整页。 -->
    <div v-else class="min-h-0 flex-1 pr-1 xl:max-h-full xl:overflow-y-auto">
    <ol class="relative space-y-2.5 before:absolute before:bottom-2 before:left-[5px] before:top-2 before:w-px before:bg-border/70">
      <li v-for="(event, idx) in sorted" :key="event.id || `${event.time}:${event.symbol}:${event.action}`" class="relative min-w-0 pl-6"
        :class="idx >= PREVIEW && !expanded ? 'hidden xl:block' : ''">
        <span class="absolute left-0 top-1.5 h-[11px] w-[11px] rounded-full border-2 border-surface bg-accent" aria-hidden="true" />
        <div class="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
          <span class="flex min-w-0 flex-wrap items-center gap-1.5">
            <span class="pill font-semibold" :class="actionTone(event.action)">{{ actionLabel(event.action) }}</span>
            <span v-if="event.mergedCount > 1" class="pill font-mono tabular-nums text-muted" data-testid="merged-count">{{ t("board.mergedFills", { n: event.mergedCount }) }}</span>
            <span class="font-semibold">{{ event.symbol ?? t("common.unknown") }}</span>
            <span :class="sideClass(event.side)">{{ sideLabel(event.side) }}</span>
          </span>
          <time class="font-mono text-xs tabular-nums text-muted" :title="eventTimeTitle(event)">{{ formatClock(event.time) }}</time>
        </div>
        <p class="mt-0.5 flex flex-wrap items-baseline justify-between gap-x-2 font-mono text-xs tabular-nums text-muted">
          <span>{{ eventSizeSummary(event) }} @ {{ formatPrice(event.price) }}</span>
          <span v-if="event.realizedPnl != null" class="font-semibold" :class="pnlClass(event.realizedPnl)">{{ signedUsd(event.realizedPnl) }}</span>
        </p>
        <p v-if="!readOnly && !unbound && !event.mine?.length" class="mt-1 text-xs font-medium text-warning">{{ t("board.noExecution") }}</p>
        <!-- 我的执行结果只在私有看板出现，精简展示执行状态与异常/拦截原因，不重复长篇持仓信息。 -->
        <template v-if="!readOnly">
          <div v-for="(execution, execIdx) in event.mine || []" :key="`${execution.bindingId ?? execution.accountName ?? 'execution'}:${execution.status ?? ''}:${execIdx}`" class="mt-1.5 min-w-0 rounded-lg border border-border/50 bg-background/50 p-2 text-xs">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="min-w-0 font-medium [overflow-wrap:anywhere]">{{ execution.accountName ?? t("common.unknown") }}</span>
              <EnvBadge :environment="environment(execution.bindingId, execution.accountName)" />
              <StatusBadge class="ml-auto" :state="executionBadgeState(execution.status)" />
            </div>
            <p v-if="execution.status === 'EXECUTED'" class="mt-1 font-mono tabular-nums text-muted">{{ sizeText(execution.qty, null, execution.price) }} · {{ t("board.slippage") }} {{ formatPct(execution.slippagePct) }}</p>
            <p v-if="executionDetail(execution)" class="mt-1 break-words font-medium text-warning">{{ executionDetail(execution) }}</p>
          </div>
        </template>
      </li>
    </ol>
    </div>
    <button v-if="sorted.length > PREVIEW" type="button" class="button-ghost mt-2 w-full shrink-0 text-xs xl:hidden" :aria-expanded="expanded" @click="expanded = !expanded">
      <component :is="expanded ? ChevronUp : ChevronDown" :size="15" aria-hidden="true" />
      {{ expanded ? t("feed.showLess") : t("feed.showMore", { shown: Math.min(PREVIEW, sorted.length), total: sorted.length }) }}
    </button>
  </aside>
</template>
