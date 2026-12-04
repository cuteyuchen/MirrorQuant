import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import OpportunityScanView from "@/views/OpportunityScanView.vue";
import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { routes } from "@/router";
import type { OpportunityAnalysis, OpportunityScan, OpportunitySignal } from "@/types/api";

function makeAnalysis(overrides: Partial<OpportunityAnalysis> = {}): OpportunityAnalysis {
  return {
    technical: {
      bias_4h: "up",
      bias_1h: "up",
      rsi_1h: 61.5,
      rsi_4h: 58.2,
      macd_hist_1h: 0.42,
      macd_hist_4h: 0.35,
      volume_ratio_1h: 1.35,
      summary: "4小时多头排列，1小时站上均线，量价配合良好。",
      ...(overrides.technical ?? {}),
    },
    funding: {
      rate: 0.0001,
      open_interest: 1234.5,
      assessment: "正常",
      ...(overrides.funding ?? {}),
    },
    sentiment: {
      score: 36,
      label: "偏多",
      summary: "由强弱指标/布林位置/量比/资金费率合成（非新闻情绪），判定为偏多（36分）。",
      ...(overrides.sentiment ?? {}),
    },
  };
}

function makeSignal(overrides: Partial<OpportunitySignal> = {}): OpportunitySignal {
  return {
    id: 1,
    symbol: "BTCUSDT",
    assetClass: "COIN",
    category: "long_ready",
    direction: "long",
    price: 100,
    triggerPrice: 100,
    stopPrice: 95,
    target1: 110,
    target2: 120,
    rr: 2,
    suggestedNotional: 2000,
    worstLoss: 100,
    confidence: 0.72,
    correlationHint: "同属主流币",
    system: {},
    ai: null,
    aiStatus: "unavailable",
    reasons: ["4小时收盘在均线上方"],
    invalidations: [],
    riskNotes: [],
    dataQuality: "ok",
    executionScore: 84,
    dataReliability: 100,
    dataIssues: [],
    analysis: makeAnalysis(),
    isOpportunity: true,
    ...overrides,
  };
}

const cleanScan: OpportunityScan = {
  id: 7,
  createdAt: "2026-11-30T02:02:00Z",
  trigger: "scheduled",
  status: "ok",
  summary: {
    total: 3,
    ready: 1,
    opportunities: 2,
    equity: 10000,
    aiStatus: "ok",
    suspect: 0,
    errors: 0,
    dataIssues: 0,
    pool: { coin: 5, equity: 30 },
  },
  error: null,
  signals: [
    makeSignal({
      id: 1,
      symbol: "ETHUSDT",
      category: "wait_long",
      executionScore: 58,
      rr: 1.8,
      aiStatus: "not_reviewed",
      ai: null,
      correlationHint: null,
    }),
    makeSignal({
      id: 2,
      symbol: "BTCUSDT",
      category: "long_ready",
      executionScore: 88,
      rr: 2.0,
      aiStatus: "ok",
      ai: { direction: "long", confidence: 0.85, reasons: ["结构稳固"], invalidations: [], riskNotes: [] },
    }),
    makeSignal({
      id: 3,
      symbol: "FLATUSDT",
      category: "excluded",
      direction: "neutral",
      isOpportunity: false,
      executionScore: 10,
      rr: null,
      price: 100,
      triggerPrice: null,
      stopPrice: null,
      target1: null,
      target2: null,
      suggestedNotional: null,
      worstLoss: null,
      confidence: 0,
      aiStatus: "disabled",
      reasons: ["4小时收盘未形成 EMA20/50 同向排列"],
      correlationHint: null,
    }),
  ],
};

const scanWithAnomalies: OpportunityScan = {
  ...cleanScan,
  status: "partial",
  summary: {
    ...cleanScan.summary,
    total: 4,
    opportunities: 2,
    ready: 1,
    aiStatus: "unavailable",
    dataIssues: 2,
  },
  signals: [
    makeSignal({
      id: 10,
      symbol: "SOLUSDT",
      category: "wait_short",
      direction: "short",
      executionScore: 62,
      dataReliability: 90,
      dataIssues: ["未取得资金费率", "未取得持仓量"],
      aiStatus: "ok",
      ai: { direction: "long", confidence: 0.61, reasons: ["短线分歧"], invalidations: [], riskNotes: [] },
      analysis: makeAnalysis({
        technical: { bias_4h: "down", bias_1h: "down", rsi_1h: 38, rsi_4h: 41, macd_hist_1h: -0.2, macd_hist_4h: -0.3, volume_ratio_1h: 1.1, summary: "4小时空头排列。" },
        funding: { rate: null, open_interest: null, assessment: "缺失" },
        sentiment: { score: -28, label: "偏空", summary: "由强弱指标/布林位置/量比/资金费率合成（非新闻情绪），判定为偏空（-28分）。" },
      }),
    }),
    makeSignal({
      id: 11,
      symbol: "BTCUSDT",
      category: "long_ready",
      executionScore: 85,
      aiStatus: "unavailable",
      ai: null,
    }),
    makeSignal({
      id: 12,
      symbol: "NOISYUSDT",
      category: "excluded",
      direction: "neutral",
      isOpportunity: false,
      executionScore: 0,
      price: null,
      triggerPrice: null,
      stopPrice: null,
      target1: null,
      target2: null,
      rr: null,
      suggestedNotional: null,
      worstLoss: null,
      confidence: 0,
      dataQuality: "error",
      dataReliability: 0,
      dataIssues: ["行情接口失败：timeout"],
      reasons: [],
      correlationHint: null,
      aiStatus: "disabled",
    }),
  ],
};

let pinia: ReturnType<typeof createPinia>;
beforeEach(() => {
  pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "admin", role: "admin" };
});
afterEach(() => {
  vi.restoreAllMocks();
});

async function mountView(scanPayload: OpportunityScan = cleanScan) {
  vi.spyOn(api, "get").mockImplementation(async endpoint => {
    if (endpoint === "/api/opportunity-scan/latest") return { item: structuredClone(scanPayload) };
    if (endpoint === "/api/opportunity-scan/history?limit=30") return { items: [{ ...scanPayload, signals: undefined }] };
    if (endpoint === "/api/opportunity-scan/experience-rules") return { items: [] };
    if (endpoint === "/api/opportunity-scan/ai-settings") {
      return {
        item: {
          enabled: false, baseUrl: "", model: "", apiKeyMasked: "", apiKeyConfigured: false,
          maxSymbols: 8, timeoutSec: 20, updatedAt: null,
        },
      };
    }
    throw new ApiError(404, "NOT_FOUND");
  });
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: "/opportunities", component: OpportunityScanView }] });
  await router.push("/opportunities");
  await router.isReady();
  const wrapper = mount(OpportunityScanView, { global: { plugins: [pinia, router], stubs: { Teleport: true } } });
  await flushPromises();
  return wrapper;
}

describe("机会扫描页", () => {
  it("按执行度降序展示机会卡、三块分析、AI 复核结论与顶部汇总", async () => {
    const wrapper = await mountView(cleanScan);
    const text = wrapper.text();
    expect(text).toContain("币圈前5 / 美股前30");
    expect(text).toContain("机会数");
    expect(text).toContain("可开数");
    expect(text).toContain("数据异常数");
    expect(text).toContain("无异常");

    // 机会卡按 executionScore 降序：BTCUSDT (88) 在 ETHUSDT (58) 之前
    const cards = wrapper.findAll("article");
    expect(cards).toHaveLength(2);
    expect(cards[0].text()).toContain("BTCUSDT");
    expect(cards[0].text()).toContain("88");
    expect(cards[0].text()).toContain("与规则方向一致");
    expect(cards[0].text()).toContain("85%");
    expect(cards[0].text()).toContain("技术分析");
    expect(cards[0].text()).toContain("资金分析");
    expect(cards[0].text()).toContain("情绪分析");
    expect(cards[0].text()).toContain("2.00");
    expect(cards[1].text()).toContain("ETHUSDT");
    expect(cards[1].text()).toContain("58");
    expect(cards[1].text()).toContain("未复核");

    // 不再存在旧的 showAll 开关
    expect(wrapper.findAll('input[type="checkbox"]').some(input => input.element.closest("label")?.textContent?.includes("查看全部"))).toBe(false);

    // 非机会标的默认折叠，展开后可见
    expect(text).not.toContain("FLATUSDT");
    const moreBtn = wrapper.findAll("button").find(btn => btn.text().includes("更多标的"));
    expect(moreBtn).toBeTruthy();
    await moreBtn!.trigger("click");
    expect(wrapper.text()).toContain("FLATUSDT");
    expect(wrapper.text()).toContain("4小时收盘未形成 EMA20/50 同向排列");
    wrapper.unmount();
  });

  it("展示数据异常区与 AI 方向冲突/不可用状态", async () => {
    const wrapper = await mountView(scanWithAnomalies);
    const text = wrapper.text();
    expect(text).toContain("数据异常");
    expect(text).toContain("SOLUSDT");
    expect(text).toContain("未取得资金费率");
    expect(text).toContain("NOISYUSDT");
    expect(text).toContain("行情接口失败：timeout");
    expect(text).toContain("与规则方向不一致");
    expect(text).toContain("AI 不可用");

    // 展开更多标的检查空原因/空字段降级为破折号
    const moreBtn = wrapper.findAll("button").find(btn => btn.text().includes("更多标的"));
    await moreBtn!.trigger("click");
    expect(wrapper.text()).toContain("—");
    wrapper.unmount();
  });

  it("路由表要求登录且仅管理员可见", () => {
    const route = routes.find(item => item.path === "/opportunities");
    expect(route?.meta).toMatchObject({ requiresAuth: true, requiresAdmin: true });
  });
});
