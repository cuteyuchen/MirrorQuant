import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory, createRouter } from "vue-router";
import AccountsView from "@/views/AccountsView.vue";
import PositionActionButtons from "@/components/PositionActionButtons.vue";
import { api } from "@/api/client";
import { useI18n } from "@/i18n";
import { useAuthStore } from "@/stores/auth";
import { useBoardStore } from "@/stores/board";
import { useDataCacheStore } from "@/stores/dataCache";
import type { Account } from "@/types/api";

const accounts: Account[] = [1, 2, 3].map(id => ({
  id, ownerUserId: 10, name: `Demo ${id}`, exchange: "binance", environment: "demo", proxyId: null,
  isEnabled: true, status: "connected",
  positions: [{ instId: "BTCUSDT", symbol: "BTCUSDT", posSide: "BOTH", pos: -1.25, curPx: 100, avgPx: 90 }],
}));
let wrapper: ReturnType<typeof mount> | undefined;
const { t } = useI18n();

beforeEach(() => {
  setActivePinia(createPinia());
  useAuthStore().user = { id: 10, username: "owner", role: "user" };
  const cache = useDataCacheStore();
  cache.accounts = { data: accounts, fetchedAt: Date.now() };
  vi.spyOn(cache, "fetchAccounts").mockResolvedValue(accounts);
  vi.spyOn(cache, "fetchProxies").mockResolvedValue([]);
  vi.spyOn(useBoardStore(), "refresh").mockResolvedValue();
});
afterEach(() => { wrapper?.unmount(); wrapper = undefined; vi.restoreAllMocks(); });

async function render(query = "") {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: "/accounts", component: AccountsView }] });
  await router.push(`/accounts${query}`);
  wrapper = mount(AccountsView, { global: { plugins: [router], stubs: { Teleport: true } } });
  await flushPromises();
  return { view: wrapper, router };
}

describe("follower position actions", () => {
  it("keeps desktop and mobile expansions independent and adds route focus", async () => {
    const { view, router } = await render("?account=1");
    const desktop = view.findAll("tbody tr[aria-expanded]");
    const mobile = view.findAll("button[aria-expanded]");
    expect(desktop.map(row => row.attributes("aria-expanded"))).toEqual(["true", "false", "false"]);
    await desktop[1].trigger("keydown", { key: "Enter" });
    expect(mobile.map(button => button.attributes("aria-expanded"))).toEqual(["true", "true", "false"]);
    await router.push("/accounts?account=3");
    await flushPromises();
    expect(desktop.map(row => row.attributes("aria-expanded"))).toEqual(["true", "true", "true"]);
    await mobile[0].trigger("click");
    expect(desktop.map(row => row.attributes("aria-expanded"))).toEqual(["false", "true", "true"]);
  });

  it("requires confirmation, sends no quantity, and refreshes accounts and board", async () => {
    const { view } = await render("?account=1");
    let resolve!: (response: { refreshed: boolean }) => void;
    const post = vi.spyOn(api, "post").mockReturnValue(new Promise(done => { resolve = done; }));
    await view.findComponent(PositionActionButtons).findAll("button")[1].trigger("click");
    expect(post).not.toHaveBeenCalled();
    const dialog = view.get('[role="dialog"]');
    expect(dialog.text()).toContain("BTCUSDT");
    expect(dialog.text()).toContain(t("side.SHORT"));
    expect(dialog.text()).toContain("1.25");
    await dialog.get("form").trigger("submit");
    await flushPromises();
    expect(post).toHaveBeenCalledExactlyOnceWith("/api/accounts/1/positions/close", { instId: "BTCUSDT", posSide: "short" });
    expect(view.get('[role="dialog"] button[type="submit"]').attributes("disabled")).toBeDefined();
    expect(view.findAllComponents(PositionActionButtons).every(group => group.props("disabled"))).toBe(true);
    resolve({ refreshed: true });
    await flushPromises();
    expect(view.find('[role="dialog"]').exists()).toBe(false);
    expect(useDataCacheStore().fetchAccounts).toHaveBeenCalledWith(true);
    expect(useBoardStore().refresh).toHaveBeenCalledWith(true);
  });

  it("validates TP/SL against the displayed side and allows a stop alone", async () => {
    const { view } = await render("?account=1");
    const post = vi.spyOn(api, "post").mockResolvedValue({ refreshed: true });
    await view.findComponent(PositionActionButtons).findAll("button")[0].trigger("click");
    const form = () => view.get('[role="dialog"] form');
    await form().trigger("submit");
    await flushPromises();
    expect(form().get('[role="alert"]').text()).toBe(t("positionAction.priceRequired"));
    await form().get('[name="slPx"]').setValue("0");
    await form().trigger("submit");
    await flushPromises();
    expect(form().get('[role="alert"]').text()).toBe(t("positionAction.positivePrice"));
    await form().get('[name="slPx"]').setValue("95");
    await form().trigger("submit");
    await flushPromises();
    expect(form().get('[role="alert"]').text()).toBe(t("positionAction.direction"));
    expect(post).not.toHaveBeenCalled();
    await form().get('[name="slPx"]').setValue("105.25");
    await form().trigger("submit");
    await flushPromises();
    expect(post).toHaveBeenCalledExactlyOnceWith("/api/accounts/1/positions/tp-sl", {
      instId: "BTCUSDT", posSide: "short", tpPx: undefined, slPx: "105.25",
    });
  });
});
