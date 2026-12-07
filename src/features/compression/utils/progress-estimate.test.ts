import { describe, expect, it } from 'vitest';

import {
  computeOutputStart,
  estimateAcrobatFitMs,
  estimatedProgress,
  estimateOpenMs,
  estimateSaveMs,
  estimateVerifyMs,
  imageProgressWeight,
  ocrInitFraction,
  splitBand,
  splitBandWithMinimums,
  startProgressRamp,
  weightedRanges,
} from './progress-estimate';

describe('estimated progress for stages that cannot report their own', () => {
  it('covers most of the band by the estimated time and never leaves it', () => {
    expect(estimatedProgress(92, 96, 1000, 0)).toBe(92);
    expect(estimatedProgress(92, 96, 1000, 1000)).toBeCloseTo(95.2, 5);
    // Long past the estimate the curve is held a step short of the ceiling, so
    // an overrun stalls the bar instead of spilling into the next phase.
    expect(estimatedProgress(92, 96, 1000, 60_000)).toBe(95.9);
    expect(estimatedProgress(92, 96, 1000, Number.MAX_SAFE_INTEGER)).toBe(95.9);
  });

  it('rises without ever going backwards', () => {
    const samples = [0, 100, 500, 2000, 8000].map((elapsed) =>
      estimatedProgress(60, 66, 1500, elapsed),
    );
    expect(samples).toStrictEqual([...samples].sort((a, b) => a - b));
  });

  it('holds still when the band is empty or the estimate is missing', () => {
    expect(estimatedProgress(96, 96, 1000, 5000)).toBe(96);
    expect(estimatedProgress(96, 92, 1000, 5000)).toBe(96);
    expect(estimatedProgress(60, 66, 0, 5000)).toBe(60);
  });
});

describe('the ramp driving those stages', () => {
  function harness() {
    const reported: number[] = [];
    let elapsed = 0;
    let tick = (): void => {};
    let cleared = 0;
    const ramp = startProgressRamp({
      from: 86,
      to: 92,
      etaMs: 1000,
      onProgress: (progress) => reported.push(progress),
      now: () => elapsed,
      setTimer: (scheduled) => {
        tick = scheduled;
        return 7;
      },
      clearTimer: (handle) => {
        cleared = handle;
      },
    });
    return {
      reported,
      ramp,
      advance: (ms: number) => {
        elapsed += ms;
        tick();
      },
      clearedHandle: () => cleared,
    };
  }

  it('reports the start of the band immediately', () => {
    expect(harness().reported).toStrictEqual([86]);
  });

  it('advances monotonically and stays inside the band', () => {
    const { reported, advance } = harness();
    for (let step = 0; step < 40; step += 1) advance(100);
    expect(reported.length).toBeGreaterThan(1);
    expect(reported).toStrictEqual([...reported].sort((a, b) => a - b));
    expect(Math.max(...reported)).toBeLessThan(92);
  });

  it('skips ticks that would repeat the last reported value', () => {
    const { reported, advance } = harness();
    // Far out on the tail the curve moves by less than the rounding step.
    for (let step = 0; step < 30; step += 1) advance(1000);
    const settled = reported.length;
    for (let step = 0; step < 30; step += 1) advance(1000);
    expect(reported.length).toBe(settled);
  });

  it('releases its timer when stopped', () => {
    const { ramp, clearedHandle } = harness();
    ramp.stop();
    expect(clearedHandle()).toBe(7);
  });
});

describe('sizing each stage against the work it actually has', () => {
  it('divides the band in proportion to the estimates', () => {
    expect(splitBand(0, 100, [1, 1])).toStrictEqual([50, 100]);
    expect(splitBand(60, 96, [3, 1])).toStrictEqual([87, 96]);
  });

  it('gives a stage with no work no width at all', () => {
    // An all-flatten job reaches neither image pass, so both collapse onto the
    // start of the band and saving the file owns the whole stretch.
    expect(splitBand(66, 96, [0, 0, 25])).toStrictEqual([66, 66, 96]);
    // A preserved document whose rasters are all lossy skips only the first.
    const [images, native] = splitBand(66, 96, [0, 440, 25]);
    expect(images).toBe(66);
    expect(native).toBeGreaterThan(66);
    expect(native).toBeLessThan(96);
  });

  it('always ends exactly on the end of the band', () => {
    for (const etas of [[1, 2, 3], [0, 0, 1], [7, 0, 0], [5]]) {
      expect(splitBand(8, 96, etas).at(-1)).toBe(96);
    }
  });

  it('falls back to equal slices when nothing has an estimate', () => {
    expect(splitBand(0, 90, [0, 0, 0])).toStrictEqual([30, 60, 90]);
  });
});

describe('splitBandWithMinimums', () => {
  it('enforces a non-zero save floor on heavy flatten and image-optimize jobs', () => {
    // 20-page flatten: 50,000 ms flatten vs 1,000 ms save still leaves >= 8% for save.
    const [flattenEnd, flattenSaveEnd] = splitBandWithMinimums(10, 96, [50_000, 1000], [0, 10]);
    expect(flattenSaveEnd).toBe(96);
    expect(96 - flattenEnd).toBeGreaterThanOrEqual(10);

    // 100-image preserve: 60,000 ms images vs 1,000 ms save never collapses save to [96, 96].
    const [imagesEnd, imagesSaveEnd] = splitBandWithMinimums(13, 96, [60_000, 1000], [0, 10]);
    expect(imagesSaveEnd).toBe(96);
    expect(96 - imagesEnd).toBeGreaterThanOrEqual(10);
  });

  it('gives zero width to inactive stages even when a floor is provided', () => {
    expect(splitBandWithMinimums(10, 96, [0, 500], [15, 10])).toStrictEqual([10, 96]);
    expect(splitBandWithMinimums(10, 96, [500, 0, 500], [5, 20, 5])).toStrictEqual([53, 53, 96]);
  });

  it('scales floors proportionally if their sum exceeds the span', () => {
    expect(splitBandWithMinimums(80, 90, [100, 300], [10, 10])).toStrictEqual([85, 90]);
  });

  it('handles empty inputs and always ends exactly at to', () => {
    expect(splitBandWithMinimums(10, 96, [], [])).toStrictEqual([]);
    expect(splitBandWithMinimums(10, 96, [0, 0], [5, 5])).toStrictEqual([53, 96]);
    expect(splitBandWithMinimums(10, 95.8, [120, 340, 80], [0, 2, 1]).at(-1)).toBe(95.8);
  });
});

describe('weightedRanges', () => {
  it('partitions ranges proportionally for mixed pages and pixel-weighted images', () => {
    const mixed = weightedRanges(10, 90, [2500, 30, 30, 2500]);
    expect(mixed).toHaveLength(4);
    expect(mixed[0][0]).toBe(10);
    expect(mixed.at(-1)?.[1]).toBe(90);
    expect(mixed[0][1] - mixed[0][0]).toBeGreaterThan(mixed[1][1] - mixed[1][0]);
    expect(mixed[1][1]).toBe(mixed[2][0]);
    expect(mixed[2][1]).toBe(mixed[3][0]);

    const smallWeight = imageProgressWeight(10_000);
    const largeWeight = imageProgressWeight(20_000_000);
    const imgRanges = weightedRanges(15, 85, [smallWeight, largeWeight]);
    expect(imgRanges[1][1] - imgRanges[1][0]).toBeGreaterThan(imgRanges[0][1] - imgRanges[0][0]);
    expect(imgRanges[1][1]).toBe(85);
  });

  it('handles empty and all-zero weights without going backwards', () => {
    expect(weightedRanges(10, 90, [])).toStrictEqual([]);
    expect(weightedRanges(10, 90, [0, 0, 0, 0])).toStrictEqual([
      [10, 30],
      [30, 50],
      [50, 70],
      [70, 90],
    ]);
  });
});

describe('document stage estimates and output band sizing', () => {
  it('sizes OPFS output band dynamically from 96 down to 92 for large files', () => {
    expect(computeOutputStart(0)).toBe(96);
    expect(computeOutputStart(1024 * 1024)).toBe(96);
    expect(computeOutputStart(100 * 1024 * 1024)).toBe(94);
    expect(computeOutputStart(200 * 1024 * 1024)).toBe(92);
    expect(computeOutputStart(1024 * 1024 * 1024)).toBe(92);
  });

  it('scales open, save, verify, and Acrobat fit estimates with size and pages', () => {
    expect(estimateOpenMs(50 * 1024 * 1024)).toBeGreaterThan(estimateOpenMs(1024 * 1024));

    const small = { fileBytes: 1024 * 1024, pages: 2, nativePages: 2, flattenedPages: 0 };
    const large = { fileBytes: 50 * 1024 * 1024, pages: 40, nativePages: 40, flattenedPages: 0 };
    const flattened = { fileBytes: 50 * 1024 * 1024, pages: 10, nativePages: 0, flattenedPages: 10 };

    expect(estimateSaveMs(large)).toBeGreaterThan(estimateSaveMs(small));
    expect(estimateVerifyMs(large)).toBeGreaterThan(estimateVerifyMs(small));
    expect(estimateAcrobatFitMs(large)).toBeGreaterThan(estimateAcrobatFitMs(small));
    expect(estimateSaveMs(small)).toBeGreaterThan(estimateVerifyMs(small));
    expect(estimateSaveMs(flattened)).toBeGreaterThan(estimateSaveMs(small));
    expect(estimateSaveMs(large)).toBeGreaterThan(estimateSaveMs(flattened));
  });

  it('applies a baseline floor to imageProgressWeight and scales with pixel area', () => {
    expect(imageProgressWeight(0)).toBeGreaterThan(0);
    expect(imageProgressWeight(-50)).toBe(imageProgressWeight(0));
    expect(imageProgressWeight(12_000_000)).toBeGreaterThan(imageProgressWeight(100_000));
  });
});

describe('ocrInitFraction', () => {
  it('maps Tesseract lifecycle statuses monotonically into [0, 1]', () => {
    const samples = [
      ocrInitFraction('loading tesseract core', 0),
      ocrInitFraction('loading tesseract core', 1),
      ocrInitFraction('initializing tesseract', 0.5),
      ocrInitFraction('loading language traineddata', 0),
      ocrInitFraction('loading language traineddata', 0.5),
      ocrInitFraction('loading language traineddata', 1),
      ocrInitFraction('initializing api', 0.5),
      ocrInitFraction('initializing api', 1),
    ];
    expect(samples.every((value) => value !== null)).toBe(true);
    const nums = samples as number[];
    expect(nums[0]).toBe(0);
    expect(nums.at(-1)).toBe(1);
    expect(nums).toStrictEqual([...nums].sort((a, b) => a - b));
  });

  it('clamps out-of-range progress and returns null for unrelated statuses', () => {
    expect(ocrInitFraction('loading language traineddata', -1)).toBeCloseTo(0.3, 5);
    expect(ocrInitFraction('loading language traineddata', 5)).toBeCloseTo(0.9, 5);
    expect(ocrInitFraction('loading language traineddata', Number.NaN)).toBeCloseTo(0.3, 5);
    expect(ocrInitFraction('recognizing text', 0.5)).toBeNull();
  });
});
