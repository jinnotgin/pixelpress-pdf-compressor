import { describe, expect, it } from 'vitest';

import {
  planHelperWorkers,
  planOcrConcurrency,
  runDynamicPool,
  type PoolHelper,
} from './worker-pool';

describe('worker pool sizing', () => {
  it('returns 0 helpers below minimum work threshold or on low-memory devices', () => {
    expect(
      planHelperWorkers({
        hardwareConcurrency: 8,
        deviceMemory: 8,
        workUnits: 3,
        minWorkUnits: 4,
      }),
    ).toBe(0);
    expect(
      planHelperWorkers({
        hardwareConcurrency: 8,
        deviceMemory: 2,
        workUnits: 20,
        minWorkUnits: 4,
      }),
    ).toBe(0);
    expect(
      planHelperWorkers({
        hardwareConcurrency: 2,
        deviceMemory: 8,
        workUnits: 20,
        minWorkUnits: 4,
      }),
    ).toBe(0);
  });

  it('caps total workers to 2 on 4 GB devices and up to 4 on 8+ GB devices', () => {
    expect(
      planHelperWorkers({
        hardwareConcurrency: 8,
        deviceMemory: 4,
        workUnits: 12,
        minWorkUnits: 4,
      }),
    ).toBe(1);
    expect(
      planHelperWorkers({
        hardwareConcurrency: 8,
        deviceMemory: 8,
        workUnits: 12,
        minWorkUnits: 4,
      }),
    ).toBe(3);
    expect(
      planHelperWorkers({
        hardwareConcurrency: 8,
        deviceMemory: 8,
        workUnits: 4,
        minWorkUnits: 4,
      }),
    ).toBe(2);
  });

  it('caps OCR concurrency sensibly by task count, cores, and memory', () => {
    expect(planOcrConcurrency({ hardwareConcurrency: 8, deviceMemory: 8, ocrTasks: 1 })).toBe(1);
    expect(planOcrConcurrency({ hardwareConcurrency: 8, deviceMemory: 2, ocrTasks: 5 })).toBe(1);
    expect(planOcrConcurrency({ hardwareConcurrency: 8, deviceMemory: 8, ocrTasks: 2 })).toBe(2);
    expect(planOcrConcurrency({ hardwareConcurrency: 8, deviceMemory: 8, ocrTasks: 10 })).toBe(3);
  });
});

describe('runDynamicPool', () => {
  const delay = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

  it('runs with coordinator immediately and steals work once helpers become ready mid-run', async () => {
    const items = [0, 1, 2, 3, 4, 5, 6, 7];
    let helperReady = false;
    const processedBy: Record<number, string> = {};
    const helper: PoolHelper<number, string> = {
      id: 1,
      isReady: () => helperReady,
      async run(item) {
        await delay(5);
        return `helper:${item}`;
      },
    };

    const results: Array<{ index: number; value: string }> = [];
    await runDynamicPool(items, {
      helpers: () => [helper],
      async runLocal(item) {
        await delay(10);
        if (item === 1) helperReady = true;
        return `local:${item}`;
      },
      onResult(item, value, index) {
        processedBy[item] = value;
        results.push({ index, value });
      },
    });

    expect(results).toHaveLength(items.length);
    expect(Object.keys(processedBy).map(Number).sort((a, b) => a - b)).toEqual(items);
    expect(Object.values(processedBy).some((v) => v.startsWith('helper:'))).toBe(true);
    expect(Object.values(processedBy).some((v) => v.startsWith('local:'))).toBe(true);
  });

  it('re-queues items when a helper fails mid-flight so no work is lost', async () => {
    const items = [0, 1, 2, 3, 4];
    let failOnce = true;
    const failingHelper: PoolHelper<number, number> = {
      id: 1,
      isReady: () => true,
      async run(item) {
        await delay(5);
        if (failOnce) {
          failOnce = false;
          throw new Error('helper crashed');
        }
        return item * 10;
      },
    };
    const errors: number[] = [];
    const seen: number[] = [];

    await runDynamicPool(items, {
      helpers: [failingHelper],
      async runLocal(item) {
        await delay(8);
        return item * 10;
      },
      onHelperError(helper) {
        errors.push(helper.id);
      },
      onResult(_item, value) {
        seen.push(value);
      },
    });

    expect(errors).toEqual([1]);
    expect(seen.sort((a, b) => a - b)).toEqual([0, 10, 20, 30, 40]);
  });

  it('stops dispatching new items immediately when shouldAbort turns true', async () => {
    const items = [0, 1, 2, 3, 4, 5];
    let aborted = false;
    const ran: number[] = [];

    await runDynamicPool(items, {
      helpers: [],
      shouldAbort: () => aborted,
      async runLocal(item) {
        ran.push(item);
        if (item === 1) aborted = true;
        return item;
      },
      onResult() {},
    });

    expect(ran).toEqual([0, 1]);
  });
});
