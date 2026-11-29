import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import OpportunityScanView from "@/views/OpportunityScanView.vue";
import { api, ApiError } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { routes } from "@/router";
import type { OpportunityScan } from "@/types/api";

const scan: OpportunityScan = {
  id: 7, createdAt: "2026-11-30T02:02:00Z", trigger: "scheduled", status: "partial",
  summary: { total: 2, ready: 1, equity: 10000, aiStatus: "unavailable", suspect: 1, errors: 0 },
  error: null,
  signals: [{
    id: 1, symbol: "BTCUSDT", assetClass: "COIN", category: "long_ready", direction: "long",
    price: 100, triggerPrice: 100, stopPrice: 95, target1: 110, target2: 120, rr: 2,
    suggestedNotional: 2000, worstLoss: 100, confidence: 0.72, correlationHint: "同属主流币",
    system: {}, ai: null, aiStatus: "unavailable", reasons: ["4小时收盘在均线上方"],
    invalidations: [], riskNotes: [], dataQuality: "ok",
  }],
};

let pinia: ReturnType<typeof createPinia>;
beforeEach(() => {
  pinia = createPinia(); setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "admin", role: "admin" };
});
afterEach(() => { vi.restoreAllMocks(); });

async function mountView() {
  vi.spyOn(api, "get").mockImplementation(async endpoint => {
    if (endpoint === "/api/opportunity-scan/latest") return { item: structuredClone(scan) };
    if (endpoint === "/api/opportunity-scan/history?limit=30") return { items: [{ ...scan, signals: undefined }] };
    if (endpoint === "/api/opportunity-scan/experience-rules") return { items: [] };
    if (endpoint === "/api/opportunity-scan/ai-settings") return { item: {
      enabled: false, baseUrl: "", model: "", apiKeyMasked: "", apiKeyConfigured: false,
      maxSymbols: 8, timeoutSec: 20, updatedAt: null,
    } };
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
  it("展示规则计划、AI 降级提示与设置区", async () => {
    const wrapper = await mountView();
    expect(wrapper.text()).toContain("BTCUSDT");
    expect(wrapper.text()).toContain("2.00");
    expect(wrapper.text()).toContain("AI 不可用");
    expect(wrapper.text()).toContain("AI 设置");
    wrapper.unmount();
  });

  it("路由表要求登录且仅管理员可见", () => {
    const route = routes.find(item => item.path === "/opportunities");
    expect(route?.meta).toMatchObject({ requiresAuth: true, requiresAdmin: true });
  });
});
