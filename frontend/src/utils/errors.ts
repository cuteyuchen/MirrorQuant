import { ApiError } from "@/api/client";
import { useI18n } from "@/i18n";
import type { ValidationIssue } from "@/types/api";

// 后端稳定错误码优先翻译；无法识别的详情保留原文，避免掩盖拒绝原因。
const knownErrors: Record<string, string> = {
  "Disable the binding and drain exposure before deletion": "errors.bindingExposure",
  "Disable the account and drain exposure before deletion": "errors.accountExposure",
  "Disable the lead and drain exposure before deletion": "errors.leadExposure",
  "Disable the account and drain exposure before changing account identity or mode": "errors.accountIdentity",
  "Binding for this Lead and Account already exists": "errors.bindingExists",
  "Portfolio ID already registered": "errors.leadExists",
  "Invalid stored risk defaults; correct settings before applying": "errors.invalidDefaults",
  "Binding has exposure, protection, or retained order history; disable it and retain its ledger": "errors.retainedLedger",
  "Drain and reconcile binding exposure before changing its mapping or protection": "errors.mappingExposure",
  "Cannot verify a flat account; keep it disabled until reconciliation succeeds": "errors.unverifiedFlat",
  "Drain physical positions and pending orders before changing or deleting the account": "errors.accountExposure",
  "Proxy is assigned; explicitly reassign accounts and leads first": "errors.proxyAssigned",
  "No binding-owned position to reduce": "reason.NO_OWNED_POS_TO_REDUCE",
  "Binding-owned position absent from exchange holdings": "reason.POS_ABSENT_ON_EXCHANGE",
  "Lead position is already closed in current snapshot; skipping historical open": "reason.LEAD_ALREADY_CLOSED",
  "Historical reduction predates this allocation's opening cycle": "reason.REDUCTION_PREDATES_ALLOC",
  "Terminal order has no newly confirmed fills; debt retained": "reason.UNFILLED_DEBT_RETAINED",
  "Exchange inventory is below allocated quantity; reconciliation required": "reason.ALLOCATION_EXCEEDS_EXCHANGE",
  "Account has unresolved orders; increases suspended": "reason.UNRESOLVED_ORDERS_SUSPEND",
  "Global kill switch is active": "reason.GLOBAL_KILL_SWITCH",
  "Binding is disabled": "reason.BINDING_DISABLED",
  "Account is disabled": "reason.ACCOUNT_DISABLED",
  "Insufficient available margin": "reason.INSUFFICIENT_MARGIN",
  "Snapshot inventory conflicts with persisted source inventory; missing causal events or target": "reasonDetail.reviewSnapshotInventoryConflict",
  "Overlapping source intervals cannot prove causal ordering": "reasonDetail.reviewOverlappingSourceIntervals",
  "Historical applied source ordering is unprovable": "reasonDetail.reviewHistoricalOrderingUnprovable",
  "Missing, malformed, reversed or future source ordering evidence": "reasonDetail.reviewMissingMalformedReversedFutureOrdering",
  "Incremental source interval lacks strictly newer evidence": "reasonDetail.reviewIncrementalIntervalNotNewer",
  "Missing, malformed or future source ordering evidence": "reasonDetail.reviewMissingMalformedFutureOrdering",
  "Consumed legacy source conflicts with persisted inventory": "reasonDetail.reviewConsumedLegacyConflict",
  "Missing, malformed, reversed or future closed-cycle evidence": "reasonDetail.reviewClosedCycleEvidenceInvalid",
  "Overlapping closed cycles cannot prove causal ordering": "reasonDetail.reviewOverlappingClosedCycles",
  "Source interval overlaps a closed-cycle boundary": "reasonDetail.reviewOverlapsClosedBoundary",
  "Late or equal source event conflicts with persisted position ordering": "reasonDetail.reviewLateOrEqualEventConflict",
  "Equal timestamps cannot order distinct source events; order IDs are not causal evidence": "reasonDetail.reviewEqualTimestampsOrderIdsNotCausal",
  "Source exit is stale or unordered": "reasonDetail.reviewSourceExitStaleOrUnordered",
  "human reconciliation required": "reasonDetail.humanReconciliationRequired",
  "Notification delivery unknown": "reasonDetail.notificationDeliveryUnknown",
  "Physical exposure cannot cover this exit and other binding allocations; reconcile ownership before any exit": "reasonDetail.physicalCoverageDeficit",
  "Reducible quantity below exchange minimum; remainder retained": "reasonDetail.reducibleBelowMin",
  "Exposure cap leaves quantity below minimum order": "reasonDetail.exposureCapBelowMin",
  "Ghost position detected: present locally but absent from lead openPositions": "reasonDetail.ghostPositionDetected",
  "Protective quote unavailable": "reasonDetail.protectiveQuoteUnavailable",
  "Spread guard triggered": "reasonDetail.spreadGuardTriggered",
  "Executable orderbook unavailable or crossed": "reasonDetail.orderbookUnavailable",
  "Slippage limit exceeded": "reasonDetail.slippageLimitExceeded",
  "Missed order rejected": "reasonDetail.missedOrderRejected",
  "Missing or future source order timestamp": "reasonDetail.missingOrFutureSourceTimestamp",
  "Leverage cap reached": "reasonDetail.leverageCapReached",
  "Source exit snapshot expired, superseded or incomparable before submission": "reasonDetail.sourceExitSnapshotExpiredBeforeSubmit",
  "Source exit snapshot became unsafe at submission boundary; no order posted": "reasonDetail.sourceExitSnapshotUnsafe",
  "Source exit allocation scope changed": "reasonDetail.sourceExitAllocationScopeChanged",
  "Source exit observation is invalid": "reasonDetail.sourceExitObservationInvalid",
  "Source exit persisted observation disappeared": "reasonDetail.sourceExitObservationDisappeared",
  "Source exit observation is stale or incomparable": "reasonDetail.sourceExitObservationStale",
  "Source exit lacks a fresh observation": "reasonDetail.sourceExitLacksFreshObservation",
  "Source exit timestamps are inconsistent": "reasonDetail.sourceExitTimestampsInconsistent",
  "Source exit delivery scope changed": "reasonDetail.sourceExitDeliveryScopeChanged",
  "Source exit identity changed": "reasonDetail.sourceExitIdentityChanged",
  "Source exit leg identity is inconsistent": "reasonDetail.sourceExitLegInconsistent",
  "Closed cycle conflicts with observed lead exposure": "reasonDetail.closedCycleConflictsExposure",
  "Source exit cycle or interval is unprovable": "reasonDetail.sourceExitCycleUnprovable",
  "Source exit instrument or allocation leg changed": "reasonDetail.sourceExitInstrumentChanged",
  "Source exit lacks allocation opening time": "reasonDetail.sourceExitLacksOpeningTime",
  REQUEST_TIMEOUT: "errors.timeout", NETWORK_ERROR: "errors.network", MOCK_READONLY: "errors.mockReadonly",
  INVALID_RESPONSE: "errors.invalidResponse",
  "Unable to read live positions": "positionAction.liveReadFailed",
  "Open position not found": "positionAction.notFound",
  "Multiple live positions match; no order was submitted": "positionAction.ambiguousPosition",
  "Exchange rejected the close order": "positionAction.closeRejected",
  "Exchange reported the close order ended without a fill": "positionAction.closeUnfilled",
  "Close order status is unknown; verify at the exchange before retrying": "positionAction.verifyBeforeRetry",
  "TP/SL could not be confirmed; verify open orders before retrying": "positionAction.verifyBeforeRetry",
  "This exchange adapter does not support TP/SL": "positionAction.unsupported",
  "Enter a take-profit and/or stop-loss price": "positionAction.priceRequired",
  "TP/SL prices are on the wrong side of the live reference price": "positionAction.direction",
  "No live reference price is available for TP/SL validation": "positionAction.noReference",
  GLOBAL_KILL_SWITCH: "reason.GLOBAL_KILL_SWITCH", BINDING_DISABLED: "reason.BINDING_DISABLED",
  CIRCUIT_BREAKER: "reason.CIRCUIT_BREAKER", LEAD_STALE: "reason.LEAD_STALE",
  ACCOUNT_DISABLED: "reason.ACCOUNT_DISABLED", INSUFFICIENT_MARGIN: "reason.INSUFFICIENT_MARGIN",
  "Invalid credentials": "errors.credentials", "Invalid username or password": "errors.credentials",
  "Invalid TOTP code": "errors.totp",
};
const HUMAN_RECONCILE_SUFFIX = "; human reconciliation required";
type TranslateFn = ReturnType<typeof useI18n>["t"];

function translateSingleReason(reason: string, t: TranslateFn): string | null {
  const parsed = parseGuardDetails(reason, t);
  if (parsed) return parsed;
  const direct = knownErrors[reason];
  if (direct) return t(direct);
  const codeKey = `reason.${reason.toUpperCase()}`;
  if (t(codeKey) !== codeKey) return t(codeKey);
  const auditKey = `audit.${reason.toUpperCase()}`;
  return t(auditKey) === auditKey ? null : t(auditKey);
}

export function reasonText(reason?: string | null): string {
  if (!reason) return useI18n().t("common.unknown");
  const { t } = useI18n();
  const single = translateSingleReason(reason, t);
  if (single !== null) return single;
  if (reason.endsWith(HUMAN_RECONCILE_SUFFIX)) {
    const base = reason.slice(0, -HUMAN_RECONCILE_SUFFIX.length);
    const mappedBase = translateSingleReason(base, t) ?? base;
    return `${mappedBase}；${t("reasonDetail.humanReconciliationRequired")}`;
  }
  if (reason.includes("; ")) {
    const parts = reason.split("; ");
    const translated = parts.map(part => translateSingleReason(part, t));
    if (translated.every((item): item is string => item !== null)) {
      return translated.join(" · ");
    }
  }
  return reason;
}
// 风控拦截与对账详情是后端固定格式的自由文本（如 "Catch-up price drift 1.72% > max 0.50% (age 39149s)"），
// 严格全匹配才转译为本地化原因行，格式稍有出入就保留原文，绝不猜测数字含义。
const DRIFT_RE = /^Catch-up price drift ([0-9]+(?:\.[0-9]+)?)% > max ([0-9]+(?:\.[0-9]+)?)% \(age ([0-9]+(?:\.[0-9]+)?)s\)$/;
const STALE_RE = /^Missed order stale: age ([0-9]+(?:\.[0-9]+)?)s > max ([0-9]+(?:\.[0-9]+)?)s$/;
const ADOPT_RE = /^Adopted existing position: my exposure ([0-9]+(?:\.[0-9]+)?)x, lead exposure ([0-9]+(?:\.[0-9]+)?)x, tolerance ([0-9]+(?:\.[0-9]+)?)%$/;
const SPREAD_RE = /^Orderbook spread ([0-9]+(?:\.[0-9]+)?)% exceeds guard ([0-9]+(?:\.[0-9]+)?)%$/;
const SLIPPAGE_RE = /^Slippage ([0-9]+(?:\.[0-9]+)?)% exceeds limit ([0-9]+(?:\.[0-9]+)?)%$/;
const DUST_RE = /^Exit remainder ([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?) below exchange minimum ([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?); absorbed to complete delivery$/i;
const REVIEW_INTENTS_RE = /^Review delivery (.+?) reconciled from durable evidence: (\d+) terminal intent\(s\), requested ([^,]+), filled ([^;]+); allocation and exchange both flat$/;
const REVIEW_NOOP_RE = /^Review delivery (.+?) reconciled from durable evidence: no intents; no position held, close was a no-op; allocation and exchange both flat$/;
const REVIEW_GENERIC_RE = /^Review delivery (.+?) reconciled from durable evidence: (.+)$/;
const CLOSE_FILL_RE = /^Confirmed close fill ([^;]+); binding remaining (.+)$/;
const FILLED_AT_RE = /^Filled ([^ ]+) @ (.+)$/;
const TPSL_GUARD_RE = /^TP\/SL\(([^)]+)\) binding allocation software guard active$/;
const TARGET_BELOW_MIN_RE = /^Target \$([0-9.]+) < min \$([0-9.]+); carried forward$/;
const OWNED_COVERS_TARGET_RE = /^Owned ([^ ]+) already covers target ([^ ]+) for lead qty (.+)$/;
const RESIDUAL_BELOW_MIN_RE = /^Residual ([^ ]+) below min notional \$([0-9.]+); already followed$/;
const RESTING_LIMIT_RE = /^Price drift ([0-9.]+)% over limit; resting limit ([^ ]+) x ([^,]+), auto-cancel after ([0-9]+)s$/;
const INSUFFICIENT_MARGIN_NEED_RE = /^Insufficient margin: need \$([0-9.]+) > usable \$([0-9.]+)$/;
const INSUFFICIENT_MARGIN_SCALE_RE = /^Insufficient margin after auto-scale: usable \$([0-9.]+) below min order$/;
const AUTO_SCALED_MARGIN_RE = /^Auto-scaled from ([^ ]+) to ([^ ]+) for avail margin \$([0-9.]+)$/;
const SINGLE_LEV_CAP_RE = /^Single symbol leverage cap \(([^)]+)x\) reached for (.+)$/;
const TOTAL_LEV_CAP_RE = /^Total portfolio leverage cap \(([^)]+)x\) reached$/;
const CAPPED_SINGLE_LEV_RE = /^Capped by single symbol leverage \(([^)]+)x\)$/;
const CAPPED_TOTAL_LEV_RE = /^Capped by total leverage \(([^)]+)x\)$/;
const DRAWDOWN_BREAKER_RE = /^Drawdown ([0-9.]+)% exceeds breaker ([0-9.]+)%$/;
const DAILY_LOSS_BREAKER_RE = /^Daily loss ([0-9.]+)% exceeds breaker ([0-9.]+)%$/;
const CONSECUTIVE_FAIL_RE = /^Consecutive order failures \((\d+)\/(\d+)\)$/;
const NOT_WHITELIST_RE = /^(.+) not in whitelist$/;
const BLACKLISTED_RE = /^(.+) is blacklisted$/;
const INSTRUMENT_UNAVAIL_RE = /^Instrument (.+) not available on ([^ (]+) \(([^)]+)\)$/;
const PROTECTIVE_QUOTE_ALLOC_RE = /^Protective quote unavailable; allocation (\d+) generation (\d+)$/;
const CANCELED_NOT_FOUND_RE = /^Exchange confirms no such order for intent (.+?) after grace window; zero fills and no exchange order id; intent canceled so the delivery can re-drive$/;
const NO_OWNED_EVIDENCE_RE = /^No binding-owned position to reduce; source evidence unavailable: (.+)$/;
const ORDER_FAILED_RE = /^Order execution failed: (.+)$/;
const LEVERAGE_TIER_RE = /^Leverage tier unavailable: (.+)$/;

function compactDecimal(raw: string): string {
  const num = Number(raw);
  if (!Number.isFinite(num)) return raw;
  return Number(num.toPrecision(6)).toString();
}
function durationText(seconds: number, t: TranslateFn): string {
  const total = Math.floor(seconds);
  if (total < 120) return t("duration.seconds", { n: total });
  if (total < 3600) return t("duration.minutes", { m: Math.floor(total / 60), s: total % 60 });
  if (total < 86400) return t("duration.hours", { h: Math.floor(total / 3600), m: Math.floor((total % 3600) / 60) });
  return t("duration.days", { d: Math.floor(total / 86400), h: Math.floor((total % 86400) / 3600) });
}
function parseGuardDetails(reason: string, t: TranslateFn): string | null {
  const simplePatterns: ReadonlyArray<readonly [RegExp, (match: RegExpExecArray) => string]> = [
    [DRIFT_RE, m => t("reasonDetail.catchupDrift", { drift: m[1], max: m[2], age: durationText(Number(m[3]), t) })],
    [STALE_RE, m => t("reasonDetail.staleOrder", { age: durationText(Number(m[1]), t), max: durationText(Number(m[2]), t) })],
    [ADOPT_RE, m => t("reasonDetail.adoptedPosition", { mine: m[1], lead: m[2], tol: m[3] })],
    [SPREAD_RE, m => t("reasonDetail.spreadGuard", { measured: m[1], guard: m[2] })],
    [SLIPPAGE_RE, m => t("reasonDetail.slippageGuard", { measured: m[1], limit: m[2] })],
    [DUST_RE, m => t("reasonDetail.exitDustAbsorbed", { rem: compactDecimal(m[1]), min: compactDecimal(m[2]) })],
    [REVIEW_INTENTS_RE, m => t("reasonDetail.reconciledReviewIntents", { deliveryId: m[1], count: m[2], requested: m[3], filled: m[4] })],
    [REVIEW_NOOP_RE, m => t("reasonDetail.reconciledReviewNoop", { deliveryId: m[1] })],
    [REVIEW_GENERIC_RE, m => t("reasonDetail.reconciledReviewGeneric", { deliveryId: m[1], basis: m[2] })],
    [CLOSE_FILL_RE, m => t("reasonDetail.confirmedCloseFill", { fill: m[1], remaining: m[2] })],
    [FILLED_AT_RE, m => t("reasonDetail.filledAtPrice", { qty: m[1], price: m[2] })],
    [TPSL_GUARD_RE, m => {
      const modeKey = `mode.${m[1]}`;
      const mode = t(modeKey) === modeKey ? m[1] : t(modeKey);
      return t("reasonDetail.tpSlSoftwareGuard", { mode });
    }],
    [TARGET_BELOW_MIN_RE, m => t("reasonDetail.targetBelowMinCarried", { target: m[1], min: m[2] })],
    [OWNED_COVERS_TARGET_RE, m => t("reasonDetail.ownedCoversTarget", { owned: m[1], target: m[2], lead: m[3] })],
    [RESIDUAL_BELOW_MIN_RE, m => t("reasonDetail.residualBelowMinFollowed", { residual: m[1], min: m[2] })],
    [RESTING_LIMIT_RE, m => t("reasonDetail.restingLimitPlaced", { drift: m[1], price: m[2], qty: m[3], ttl: m[4] })],
    [INSUFFICIENT_MARGIN_NEED_RE, m => t("reasonDetail.insufficientMarginNeed", { need: m[1], usable: m[2] })],
    [INSUFFICIENT_MARGIN_SCALE_RE, m => t("reasonDetail.insufficientMarginAutoScale", { usable: m[1] })],
    [AUTO_SCALED_MARGIN_RE, m => t("reasonDetail.autoScaledMargin", { requested: m[1], scaled: m[2], avail: m[3] })],
    [SINGLE_LEV_CAP_RE, m => t("reasonDetail.singleLeverageCapReached", { cap: m[1], inst: m[2] })],
    [TOTAL_LEV_CAP_RE, m => t("reasonDetail.totalLeverageCapReached", { cap: m[1] })],
    [CAPPED_SINGLE_LEV_RE, m => t("reasonDetail.cappedBySingleLeverage", { cap: m[1] })],
    [CAPPED_TOTAL_LEV_RE, m => t("reasonDetail.cappedByTotalLeverage", { cap: m[1] })],
    [DRAWDOWN_BREAKER_RE, m => t("reasonDetail.drawdownBreaker", { dd: m[1], limit: m[2] })],
    [DAILY_LOSS_BREAKER_RE, m => t("reasonDetail.dailyLossBreaker", { loss: m[1], limit: m[2] })],
    [CONSECUTIVE_FAIL_RE, m => t("reasonDetail.consecutiveFailuresBreaker", { count: m[1], max: m[2] })],
    [NOT_WHITELIST_RE, m => t("reasonDetail.symbolNotInWhitelist", { symbol: m[1] })],
    [BLACKLISTED_RE, m => t("reasonDetail.symbolBlacklisted", { symbol: m[1] })],
    [INSTRUMENT_UNAVAIL_RE, m => t("reasonDetail.instrumentUnavailable", { inst: m[1], exchange: m[2], env: m[3] })],
    [PROTECTIVE_QUOTE_ALLOC_RE, m => t("reasonDetail.protectiveQuoteUnavailableAlloc", { alloc: m[1], gen: m[2] })],
    [CANCELED_NOT_FOUND_RE, m => t("reasonDetail.canceledOrderNotFound", { intent: m[1] })],
    [NO_OWNED_EVIDENCE_RE, m => t("reasonDetail.noOwnedPosEvidenceUnavailable", { detail: translateSingleReason(m[1], t) ?? m[1] })],
    [ORDER_FAILED_RE, m => t("reasonDetail.orderExecutionFailed", { detail: m[1] })],
    [LEVERAGE_TIER_RE, m => t("reasonDetail.leverageTierUnavailable", { detail: m[1] })],
  ];
  for (const [pattern, formatter] of simplePatterns) {
    const match = pattern.exec(reason);
    if (match) return formatter(match);
  }
  return null;
}
export function errorMessage(cause: unknown): string {
  const { t } = useI18n();
  if (cause instanceof ApiError) {
    const detail = cause.data?.detail;
    const code = detail && !Array.isArray(detail) && typeof detail === "object" ? detail.code : cause.data?.code;
    const mapped = knownErrors[code || ""] || knownErrors[cause.detail];
    if (mapped) return t(mapped);
    if (cause.status === 401) return t("errors.unauthorized");
    if (cause.status === 403) return t("errors.forbidden");
    if (cause.status === 422) return t("errors.validation");
    if (cause.detail && !cause.detail.startsWith("HTTP ")) return reasonText(cause.detail);
    return t("errors.http", { status: cause.status });
  }
  return t("errors.network");
}
function issueText(issue: ValidationIssue) {
  const { t } = useI18n();
  const type = issue.type;
  if (type === "missing") return t("validation.required");
  if (type === "greater_than") return t("validation.gt", { n: issue.ctx?.gt ?? "—" });
  if (type === "greater_than_equal") return t("validation.min", { n: issue.ctx?.ge ?? "—" });
  if (type === "less_than_equal") return t("validation.max", { n: issue.ctx?.le ?? "—" });
  if (type.includes("int")) return t("validation.integer");
  if (type.includes("float")) return t("validation.number");
  if (type === "string_too_short") return t("validation.minLength", { n: issue.ctx?.min_length ?? "—" });
  if (type === "string_too_long") return t("validation.maxLength", { n: issue.ctx?.max_length ?? "—" });
  return t("validation.invalid");
}
export function fieldErrors(cause: unknown): Record<string, string> {
  if (!(cause instanceof ApiError) || !Array.isArray(cause.data?.detail)) return {};
  return Object.fromEntries(cause.data.detail.map(issue => [
    issue.loc.filter(part => part !== "body").join(".").replace(/[A-Z]/g, char => `_${char.toLowerCase()}`),
    issueText(issue),
  ]));
}
