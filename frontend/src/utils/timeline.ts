import type { BoardEvent, BoardExecution } from "@/types/api";
import { finiteNumber } from "./format";
import { normalizeSide } from "./status";

export const REDUCE_COALESCE_WINDOW_MS = 5 * 60 * 1000;

export interface TimelineExecution extends BoardExecution {
  detailList?: string[];
}

export interface TimelineEvent extends Omit<BoardEvent, "mine"> {
  mergedCount: number;
  startTime: number | null;
  mine: TimelineExecution[] | null;
}

function cleanSum(values: number[]): number {
  return Number(values.reduce((acc, value) => acc + value, 0).toPrecision(12));
}

function sumOptional(values: Array<number | null | undefined>): number | null {
  const nums: number[] = [];
  for (const raw of values) {
    const num = finiteNumber(raw);
    if (num === null) return null;
    nums.push(num);
  }
  return cleanSum(nums);
}

function weightedAverage(pairs: Array<{ value: number | null | undefined; weight: number | null | undefined }>): number | null {
  const valid: Array<{ value: number; weight: number | null }> = [];
  for (const pair of pairs) {
    const value = finiteNumber(pair.value);
    if (value === null) return null;
    const weight = finiteNumber(pair.weight);
    valid.push({ value, weight: weight !== null && weight > 0 ? weight : null });
  }
  if (!valid.length) return null;
  if (valid.every(item => item.weight !== null)) {
    const totalWeight = valid.reduce((acc, item) => acc + item.weight!, 0);
    const weighted = valid.reduce((acc, item) => acc + item.value * item.weight!, 0);
    return Number((weighted / totalWeight).toPrecision(12));
  }
  return Number((valid.reduce((acc, item) => acc + item.value, 0) / valid.length).toPrecision(12));
}

function isPerFillDetail(detail: string): boolean {
  return detail.includes("Intent accounting key") || /^Confirmed close fill /.test(detail) || /^Filled /.test(detail);
}

function mergeExecutions(items: BoardEvent[]): TimelineExecution[] | null {
  if (items.every(item => item.mine == null)) return null;
  if (items.length === 1) {
    return items[0].mine ? items[0].mine.map(exec => ({ ...exec })) : [];
  }
  const flat = items.flatMap(item => item.mine || []);
  if (!flat.length) return [];
  const grouped = new Map<string, BoardExecution[]>();
  for (const exec of flat) {
    const key = `${exec.bindingId ?? ""}|${exec.accountName ?? ""}|${(exec.status ?? "").toUpperCase()}`;
    const list = grouped.get(key);
    if (list) list.push(exec);
    else grouped.set(key, [exec]);
  }
  const merged: TimelineExecution[] = [];
  for (const execs of grouped.values()) {
    if (execs.length === 1) {
      merged.push({ ...execs[0] });
      continue;
    }
    const statusUpper = (execs[0].status ?? "").toUpperCase();
    const isFill = statusUpper === "EXECUTED" || statusUpper === "PARTIAL";
    const uniqueDetails: string[] = [];
    for (const exec of execs) {
      const text = exec.details?.trim();
      if (!text) continue;
      if (isFill && isPerFillDetail(text)) continue;
      if (!uniqueDetails.includes(text)) uniqueDetails.push(text);
    }
    merged.push({
      bindingId: execs[0].bindingId,
      accountName: execs[0].accountName,
      status: execs[0].status,
      qty: sumOptional(execs.map(exec => exec.qty)),
      price: weightedAverage(execs.map(exec => ({ value: exec.price, weight: exec.qty }))),
      slippagePct: weightedAverage(execs.map(exec => ({ value: exec.slippagePct, weight: exec.qty }))),
      spreadPct: weightedAverage(execs.map(exec => ({ value: exec.spreadPct, weight: exec.qty }))),
      details: uniqueDetails[0] ?? null,
      ...(uniqueDetails.length ? { detailList: uniqueDetails } : {}),
    });
  }
  return merged;
}

interface TimelineGroup {
  items: BoardEvent[];
  minTime: number | null;
}

/**
 * Coalesce consecutive REDUCE events for the same (symbol, side) within 5 minutes
 * into a single summary entry while preserving descending timeline order and keeping
 * OPEN / ADD / CLOSE events unmerged.
 */
export function coalesceTimelineEvents(events: BoardEvent[] | null | undefined): TimelineEvent[] {
  if (!events?.length) return [];
  const ordered = [...events].sort((a, b) => (b.time ?? -Infinity) - (a.time ?? -Infinity));
  const groups: TimelineGroup[] = [];
  const activeReduceGroup = new Map<string, number>();

  for (const event of ordered) {
    const action = event.action?.toUpperCase();
    const symbol = event.symbol?.trim() || null;
    const side = normalizeSide(event.side);
    const time = finiteNumber(event.time);
    const posKey = symbol && side !== "UNKNOWN" ? `${symbol}:${side}` : null;

    if (action === "REDUCE" && posKey && time !== null) {
      const existingIdx = activeReduceGroup.get(posKey);
      if (existingIdx !== undefined) {
        const group = groups[existingIdx];
        if (group.minTime !== null && group.minTime - time <= REDUCE_COALESCE_WINDOW_MS) {
          group.items.push(event);
          group.minTime = time;
          continue;
        }
      }
      groups.push({ items: [event], minTime: time });
      activeReduceGroup.set(posKey, groups.length - 1);
      continue;
    }

    if (posKey) activeReduceGroup.delete(posKey);
    groups.push({ items: [event], minTime: time });
  }

  return groups.map(({ items }) => {
    if (items.length === 1) {
      const item = items[0];
      return {
        ...item,
        mergedCount: 1,
        startTime: finiteNumber(item.time),
        mine: item.mine ? item.mine.map(exec => ({ ...exec })) : null,
      };
    }
    const times = items.map(item => finiteNumber(item.time)).filter((value): value is number => value !== null);
    const latest = items[0];
    return {
      id: `merged:${items.map(item => item.id ?? item.time ?? "").join(",")}`,
      time: times[0] ?? latest.time,
      startTime: times[times.length - 1] ?? times[0] ?? null,
      symbol: latest.symbol,
      side: latest.side,
      action: "REDUCE",
      qty: sumOptional(items.map(item => item.qty)),
      price: weightedAverage(items.map(item => ({ value: item.price, weight: item.qty }))),
      realizedPnl: sumOptional(items.map(item => item.realizedPnl)),
      mergedCount: items.length,
      mine: mergeExecutions(items),
    };
  });
}
