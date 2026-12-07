/**
 * A stand-in for progress the worker genuinely cannot measure.
 *
 * PyMuPDF's own image pass and `save()` are single blocking calls, and Pyodide
 * runs on the worker thread — so a timer inside the worker would be frozen for
 * exactly as long as the call it is meant to cover. The ramp therefore runs on
 * the UI thread, driven by a duration the worker estimates before it blocks.
 *
 * It approaches the end of its band asymptotically and never arrives, so an
 * estimate that turns out too short shows up as the bar slowing to a crawl just
 * short of the next phase rather than overshooting into it.
 */

import { IMAGE_PROGRESS_PIXEL_FLOOR, STAGE_ESTIMATE_MS } from '../config';

/** How much of the band is covered by the time the estimated duration elapses. */
const SPENT_AT_ETA = 0.8;

/** Roughly ten updates a second: smooth enough for a bar, cheap enough to render. */
const TICK_MS = 100;

/**
 * How far short of the band the ramp is held. The curve only approaches its
 * ceiling in theory; past roughly forty times the estimate `exp()` underflows
 * to zero and the arithmetic lands exactly on it, which would let an estimate
 * that ran long spill into the phase that follows.
 */
const CEILING_GAP = 0.1;

export interface ProgressRampOptions {
  from: number;
  to: number;
  etaMs: number;
  onProgress: (progress: number) => void;
  /** Injectable for tests; defaults to the real timer and clock. */
  now?: () => number;
  setTimer?: (tick: () => void, ms: number) => number;
  clearTimer?: (handle: number) => void;
}

export interface ProgressRamp {
  stop: () => void;
}

/** Where an asymptotic ramp sits after `elapsed`. Never reaches `to`. */
export function estimatedProgress(
  from: number,
  to: number,
  etaMs: number,
  elapsed: number,
): number {
  if (to <= from) return from;
  if (!(etaMs > 0) || elapsed <= 0) return from;
  // Position is derived from elapsed wall clock rather than accumulated, so a
  // backgrounded tab that stops ticking resumes at the right place instead of
  // lagging by however long it was hidden.
  const tau = etaMs / -Math.log(1 - SPENT_AT_ETA);
  const reached = from + (to - from) * (1 - Math.exp(-elapsed / tau));
  return Math.max(from, Math.min(reached, to - CEILING_GAP));
}

export function startProgressRamp({
  from,
  to,
  etaMs,
  onProgress,
  now = () => Date.now(),
  setTimer = (tick, ms) => self.setInterval(tick, ms),
  clearTimer = (handle) => self.clearInterval(handle),
}: ProgressRampOptions): ProgressRamp {
  const startedAt = now();
  let last = from;
  onProgress(from);
  const handle = setTimer(() => {
    const next = Math.round(estimatedProgress(from, to, etaMs, now() - startedAt) * 10) / 10;
    // The tail of the curve moves in fractions of a percent; skipping repeats
    // keeps a long stall from re-rendering the queue ten times a second.
    if (next > last) {
      last = next;
      onProgress(next);
    }
  }, TICK_MS);
  return {
    stop: () => clearTimer(handle),
  };
}

/**
 * Divide `[from, to]` between stages in proportion to how long each is expected
 * to take, returning the boundary after each one. A stage with no work gets no
 * width, so the bar never sits in a stretch where nothing is happening — which
 * is the difference between strategies here. Flattening does everything in the
 * per-page pass and reaches no image pass at all; preserving is the reverse.
 */
export function splitBand(from: number, to: number, etas: readonly number[]): number[] {
  const total = etas.reduce((sum, eta) => sum + eta, 0);
  let boundary = from;
  return etas.map((eta) => {
    boundary += total > 0 ? ((to - from) * eta) / total : (to - from) / etas.length;
    return Math.round(boundary * 10) / 10;
  });
}

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

/**
 * Like `splitBand`, but reserves a minimum width for each active stage (`eta > 0`)
 * so fast estimates cannot crush slow-in-WASM stages (such as `save()`) to 0%.
 */
export function splitBandWithMinimums(
  from: number,
  to: number,
  etas: readonly number[],
  minWidths: readonly number[],
): number[] {
  if (etas.length === 0) return [];
  const span = Math.max(0, to - from);
  const activeEtas = etas.map((eta) => (eta > 0 ? eta : 0));
  const totalActiveEta = activeEtas.reduce((sum, eta) => sum + eta, 0);
  if (totalActiveEta <= 0) return splitBand(from, to, etas);

  const rawFloors = activeEtas.map((eta, index) =>
    eta > 0 ? Math.max(0, minWidths[index] ?? 0) : 0,
  );
  const floorSum = rawFloors.reduce((sum, width) => sum + width, 0);
  const floorScale = floorSum > span && floorSum > 0 ? span / floorSum : 1;
  const floors = rawFloors.map((width) => width * floorScale);
  const usedFloor = floors.reduce((sum, width) => sum + width, 0);
  const remaining = Math.max(0, span - usedFloor);

  let boundary = from;
  const endTarget = round1(Math.max(from, to));
  return activeEtas.map((eta, index) => {
    const width = eta > 0 ? floors[index] + (remaining * eta) / totalActiveEta : 0;
    boundary += width;
    return index === activeEtas.length - 1 ? endTarget : round1(boundary);
  });
}

/** Partition `[from, to]` into contiguous `[start, end]` ranges weighted by cost. */
export function weightedRanges(
  from: number,
  to: number,
  weights: readonly number[],
): Array<[number, number]> {
  if (weights.length === 0) return [];
  const span = Math.max(0, to - from);
  const safeWeights = weights.map((weight) => Math.max(0, weight));
  const total = safeWeights.reduce((sum, weight) => sum + weight, 0);
  const endTarget = round1(Math.max(from, to));

  let acc = from;
  let prev = round1(from);
  return safeWeights.map((weight, index) => {
    const width = total > 0 ? (span * weight) / total : span / safeWeights.length;
    acc += width;
    const next = index === safeWeights.length - 1 ? endTarget : round1(acc);
    const range: [number, number] = [prev, next];
    prev = next;
    return range;
  });
}

/** Choose where the OPFS output-copy band `[outputStart, 99]` begins based on file size. */
export function computeOutputStart(fileBytes: number): number {
  return Math.max(
    92,
    Math.min(96, round1(96 - Math.max(0, fileBytes) / (50 * 1024 * 1024))),
  );
}

export interface SaveEstimateInput {
  fileBytes: number;
  pages: number;
  nativePages: number;
  flattenedPages: number;
}

function estimatedOutputMb({ fileBytes, pages, nativePages, flattenedPages }: SaveEstimateInput): number {
  const nativeShare = pages > 0 ? Math.max(0, Math.min(1, nativePages / pages)) : 1;
  return (Math.max(0, fileBytes) * nativeShare) / (1024 * 1024) + Math.max(0, flattenedPages) * 0.4;
}

function estimateDocumentStageMs(
  input: SaveEstimateInput,
  base: number,
  perPage: number,
  perMb: number,
): number {
  return Math.round(
    base + Math.max(0, input.pages) * perPage + estimatedOutputMb(input) * perMb,
  );
}

/** Estimate milliseconds for `pp_open` based on source file size. */
export function estimateOpenMs(fileBytes: number): number {
  return Math.round(
    STAGE_ESTIMATE_MS.openBase +
      (Math.max(0, fileBytes) / (1024 * 1024)) * STAGE_ESTIMATE_MS.openPerMb,
  );
}

/** Estimate milliseconds for PyMuPDF `save(..., garbage=4, deflate=True, use_objstms=True)`. */
export function estimateSaveMs(input: SaveEstimateInput): number {
  return estimateDocumentStageMs(
    input,
    STAGE_ESTIMATE_MS.saveBase,
    STAGE_ESTIMATE_MS.savePerPage,
    STAGE_ESTIMATE_MS.savePerMb,
  );
}

/** Estimate milliseconds to re-open and verify the saved PDF. */
export function estimateVerifyMs(input: SaveEstimateInput): number {
  return estimateDocumentStageMs(
    input,
    STAGE_ESTIMATE_MS.verifyBase,
    STAGE_ESTIMATE_MS.verifyPerPage,
    STAGE_ESTIMATE_MS.verifyPerMb,
  );
}

/** Estimate milliseconds to rescale oversized pages for Adobe Acrobat's 200-inch limit. */
export function estimateAcrobatFitMs(input: SaveEstimateInput): number {
  return estimateDocumentStageMs(
    input,
    STAGE_ESTIMATE_MS.acrobatBase,
    STAGE_ESTIMATE_MS.acrobatPerPage,
    STAGE_ESTIMATE_MS.acrobatPerMb,
  );
}

/** Cost weight for an embedded image, combining fixed setup overhead and pixel area. */
export function imageProgressWeight(pixels: number): number {
  return IMAGE_PROGRESS_PIXEL_FLOOR + Math.max(0, pixels);
}

const OCR_INIT_BANDS: Record<string, readonly [number, number]> = {
  'loading tesseract core': [0, 0.2],
  'initializing tesseract': [0.2, 0.3],
  'loading language traineddata': [0.3, 0.9],
  'initializing api': [0.9, 1.0],
};

/** Map Tesseract initialization lifecycle statuses into `[0, 1]`, or `null` if unrelated. */
export function ocrInitFraction(status: string, progress: number): number | null {
  const band = OCR_INIT_BANDS[status];
  if (!band) return null;
  const clamped = Number.isFinite(progress) ? Math.max(0, Math.min(1, progress)) : 0;
  return band[0] + (band[1] - band[0]) * clamped;
}
