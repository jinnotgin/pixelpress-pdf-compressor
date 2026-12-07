export interface HelperPoolPlanInput {
  hardwareConcurrency?: number;
  deviceMemory?: number;
  workUnits: number;
  minWorkUnits: number;
  maxTotalWorkers?: number;
}

export interface OcrConcurrencyInput {
  hardwareConcurrency?: number;
  deviceMemory?: number;
  ocrTasks: number;
}

/**
 * Decide how many helper Web Workers to attach alongside the coordinator.
 * Bounded by CPU cores, browser deviceMemory hints, and minimum work size
 * so short jobs avoid multi-worker Pyodide startup overhead.
 */
export function planHelperWorkers({
  hardwareConcurrency,
  deviceMemory,
  workUnits,
  minWorkUnits,
  maxTotalWorkers = 4,
}: HelperPoolPlanInput): number {
  if (deviceMemory != null && deviceMemory <= 2) return 0;
  if (workUnits < minWorkUnits) return 0;

  const effectiveMaxTotal =
    deviceMemory != null && deviceMemory <= 4 ? Math.min(maxTotalWorkers, 2) : maxTotalWorkers;
  const cores = Math.max(1, (hardwareConcurrency || 2) - 1);
  const totalWorkers = Math.min(effectiveMaxTotal, cores);
  return Math.max(0, Math.min(totalWorkers - 1, Math.floor(workUnits / 2)));
}

/**
 * Decide how many concurrent Tesseract workers to run for OCR pages.
 */
export function planOcrConcurrency({
  hardwareConcurrency,
  deviceMemory,
  ocrTasks,
}: OcrConcurrencyInput): number {
  if (ocrTasks <= 1 || (deviceMemory != null && deviceMemory <= 2)) return 1;
  return Math.min(3, ocrTasks, Math.max(1, (hardwareConcurrency || 2) - 1));
}

export interface PoolHelper<T, R> {
  readonly id: number;
  isReady: () => boolean;
  run: (item: T) => Promise<R>;
}

export interface DynamicPoolOptions<T, R> {
  runLocal: (item: T) => Promise<R>;
  helpers: Iterable<PoolHelper<T, R>> | (() => Iterable<PoolHelper<T, R>>);
  onResult: (item: T, result: R, index: number) => Promise<void> | void;
  shouldAbort?: () => boolean;
  onHelperError?: (helper: PoolHelper<T, R>, error: unknown) => void;
  yieldEventLoop?: () => Promise<void>;
}

interface PendingEntry<T> {
  item: T;
  index: number;
}

type HelperSettlement<T, R> =
  | { status: 'fulfilled'; helper: PoolHelper<T, R>; entry: PendingEntry<T>; value: R }
  | { status: 'rejected'; helper: PoolHelper<T, R>; entry: PendingEntry<T>; error: unknown };

function defaultYield(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

/**
 * Work-stealing pool shared between the synchronous-WASM coordinator worker and
 * zero or more asynchronous helper workers. Coordinator starts immediately and
 * yields between local items so incoming MessagePort completions are never starved.
 */
export async function runDynamicPool<T, R>(
  items: readonly T[],
  {
    runLocal,
    helpers,
    onResult,
    shouldAbort,
    onHelperError,
    yieldEventLoop = defaultYield,
  }: DynamicPoolOptions<T, R>,
): Promise<void> {
  if (!items.length || shouldAbort?.()) return;

  const pending: PendingEntry<T>[] = items.map((item, index) => ({ item, index }));
  const inFlight = new Set<number>();
  const failedHelpers = new Set<number>();
  const completed: HelperSettlement<T, R>[] = [];
  let wakeup: (() => void) | null = null;

  const notify = (): void => {
    if (wakeup) {
      const resolve = wakeup;
      wakeup = null;
      resolve();
    }
  };

  const waitForSettlement = (): Promise<void> => {
    if (completed.length > 0) return Promise.resolve();
    return new Promise((resolve) => {
      wakeup = resolve;
    });
  };

  const listHelpers = (): Iterable<PoolHelper<T, R>> =>
    typeof helpers === 'function' ? helpers() : helpers;

  const dispatchIdleHelpers = (): void => {
    if (shouldAbort?.()) return;
    for (const helper of listHelpers()) {
      if (!pending.length || shouldAbort?.()) break;
      if (failedHelpers.has(helper.id) || inFlight.has(helper.id) || !helper.isReady()) {
        continue;
      }
      const entry = pending.shift()!;
      inFlight.add(helper.id);
      helper.run(entry.item).then(
        (value) => {
          completed.push({ status: 'fulfilled', helper, entry, value });
          notify();
        },
        (error) => {
          completed.push({ status: 'rejected', helper, entry, error });
          notify();
        },
      );
    }
  };

  const drainCompleted = async (): Promise<void> => {
    while (completed.length > 0) {
      const outcome = completed.shift()!;
      inFlight.delete(outcome.helper.id);
      if (outcome.status === 'fulfilled') {
        if (!shouldAbort?.()) {
          await onResult(outcome.entry.item, outcome.value, outcome.entry.index);
        }
      } else {
        failedHelpers.add(outcome.helper.id);
        onHelperError?.(outcome.helper, outcome.error);
        if (!shouldAbort?.()) {
          pending.unshift(outcome.entry);
        }
      }
    }
  };

  while ((pending.length > 0 || inFlight.size > 0) && !shouldAbort?.()) {
    await drainCompleted();
    if (shouldAbort?.()) break;

    dispatchIdleHelpers();
    if (shouldAbort?.()) break;

    if (pending.length > 0) {
      const entry = pending.shift()!;
      const value = await runLocal(entry.item);
      if (shouldAbort?.()) break;
      await onResult(entry.item, value, entry.index);
      if (pending.length > 0 || inFlight.size > 0) {
        await yieldEventLoop();
      }
    } else if (inFlight.size > 0) {
      await waitForSettlement();
    }
  }
}
