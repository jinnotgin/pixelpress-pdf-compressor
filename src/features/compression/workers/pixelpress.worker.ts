/// <reference lib="webworker" />
/**
 * PixelPress processing worker.
 *
 * Loads Pyodide + PyMuPDF from the CDN, runs the PDF pipeline defined in
 * `pixelpress.py`, and (when available) streams inputs and results through the
 * Origin Private File System so nothing large sits in memory. Optional multilingual
 * OCR is done with Tesseract, also loaded from the CDN on first use.
 *
 * This module is a direct port of the worker that was inlined in the original
 * single-file `pixelpress-browser.html`.
 */
import {
  FINALIZE_SCAN_MAX_BAND,
  FINALIZE_SCAN_NO_IMAGE_MAX_BAND,
  FINALIZE_SCAN_SHARE,
  IMAGE_DETAIL_TARGETS,
  OCR_LANGUAGE_LABELS,
  OCR_RENDER_DPI,
  OPFS_CHUNK_SIZE as CHUNK_SIZE,
  ORIGINAL_KEPT_WARNING,
  PYODIDE_INDEX_URL,
  PYODIDE_MODULE_URL,
  STAGE_ESTIMATE_MS as ETA,
  TESSERACT_MODULE_URL as TESSERACT_URL,
} from '../config';
import {
  type PageAnalysis,
  type ResolvedSettings,
  type TextSummary,
  type WorkerFallback,
  type WorkerInbound,
} from '../types';
import { AUTO_STRATEGY_THRESHOLDS, explainPageStrategy } from '../utils/strategy';
import {
  type FatalRiskPhase,
  isRuntimeBoundsTrap,
  recoveryForFatalError,
} from '../utils/worker-recovery';
import {
  computeOutputStart,
  estimateAcrobatFitMs,
  estimateOpenMs,
  estimateSaveMs,
  estimateVerifyMs,
  imageProgressWeight,
  ocrInitFraction,
  splitBand,
  splitBandWithMinimums,
  weightedRanges,
} from '../utils/progress-estimate';
import {
  planHelperWorkers,
  planOcrConcurrency,
  runDynamicPool,
  type PoolHelper,
} from '../utils/worker-pool';
import PYTHON_SOURCE from './pixelpress.py?raw';

declare const self: DedicatedWorkerGlobalScope;

const IS_HELPER = typeof self.name === 'string' && self.name.startsWith('pixelpress-helper');

let pyodide: any = null;
let ocrWorkers: any[] = [];
let createOCRWorker: ((...args: any[]) => any) | null = null;
let ocrPoolProgress: {
  jobId: string;
  from: number;
  to: number;
  totalTiles: number;
  completedTiles: number;
  activeBySlot: Map<number, { page: number; pages: number; progress: number }>;
} | null = null;
let ocrInitProgress: {
  jobId: string;
  from: number;
  to: number;
  languageLabel: string;
} | null = null;

interface HelperClient {
  id: number;
  port: MessagePort;
  booted: boolean;
  openedJobId: string | null;
  openingJobId: string | null;
  nextRequestId: number;
  pending: Map<number, { resolve: (value: any) => void; reject: (error: Error) => void }>;
}

const helperClients = new Map<number, HelperClient>();
let activeHelperJob: { id: string; file: File; settingsJson: string } | null = null;

let helperBooted = false;
let helperPort: MessagePort | null = null;
const helperMountedPaths = new Map<string, string>();

function send(type: string, payload: Record<string, unknown> = {}): void {
  self.postMessage({ type, ...payload });
}

function sendEstimate(
  id: string,
  from: number,
  to: number,
  etaMs: number,
  message: string,
): void {
  send('progress-estimate', {
    id,
    from,
    to,
    etaMs: Math.round(etaMs),
    message,
  });
}

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

/**
 * The fixed boundaries of the bar. Everything up to `pagesStart` costs roughly
 * the same whatever the job is doing, so those bands are constants; the split
 * of `pagesStart` to `processingEnd` between the per-page pass and finalisation
 * depends on the strategy and document weight, and `processingEnd` leaves extra
 * headroom for large OPFS copies before `outputEnd`.
 */
const PROGRESS = {
  stageStart: 1,
  stageEnd: 4,
  analysisStart: 4,
  analysisLoopEnd: 8.5,
  analysisEnd: 10,
  pagesStart: 10,
  outputEnd: 99,
} as const;

function safeMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : String(error);
}

async function boot(): Promise<void> {
  try {
    if (!IS_HELPER) {
      send('runtime', { status: 'loading', message: 'Loading Python runtime' });
    }
    const pyodideModule: any = await import(/* @vite-ignore */ PYODIDE_MODULE_URL);
    const loadPyodide = pyodideModule.loadPyodide ?? pyodideModule.default?.loadPyodide;
    pyodide = await loadPyodide({ indexURL: PYODIDE_INDEX_URL });
    if (!IS_HELPER) {
      send('runtime', { status: 'loading', message: 'Loading PDF engine' });
    }
    await pyodide.loadPackage(['pymupdf', 'pillow']);
    await pyodide.runPythonAsync(PYTHON_SOURCE);
    if (IS_HELPER) {
      helperBooted = true;
      helperPort?.postMessage({ type: 'helper-ready' });
      return;
    }
    const opfs = Boolean(
      self.isSecureContext && navigator.storage && navigator.storage.getDirectory,
    );
    send('runtime', { status: 'ready', message: opfs ? 'Ready' : 'Ready (memory only)', opfs });
  } catch (error) {
    if (IS_HELPER) {
      helperPort?.postMessage({ type: 'helper-boot-error', error: safeMessage(error) });
    } else {
      send('runtime', { status: 'error', message: safeMessage(error) });
    }
  }
}

function callPython(name: string, ...args: unknown[]): any {
  const callable = pyodide.globals.get(name);
  try {
    return callable(...args);
  } finally {
    callable.destroy();
  }
}

function toOwnedUint8Array(value: Uint8Array): Uint8Array {
  const heapBuffer = pyodide?._module?.HEAPU8?.buffer;
  if (
    value.byteOffset === 0 &&
    value.byteLength === value.buffer.byteLength &&
    (!heapBuffer || value.buffer !== heapBuffer)
  ) {
    return value;
  }
  return value.slice();
}

function callPythonBytes(name: string, ...args: unknown[]): Uint8Array | null {
  const result = callPython(name, ...args);
  if (result == null) return null;
  if (result instanceof Uint8Array) return toOwnedUint8Array(result);
  try {
    const converted = result.toJs({ create_proxies: false }) as Uint8Array;
    return toOwnedUint8Array(converted);
  } finally {
    if (typeof result.destroy === 'function') result.destroy();
  }
}

function callPythonFlattenStandalone(
  jobId: string,
  pageIndex: number,
  restoreText: boolean,
  planJson: string | null = null,
): { metaJson: string; jpegs: Uint8Array[] } {
  const result = callPython('pp_flatten_page_standalone', jobId, pageIndex, restoreText, planJson);
  try {
    const tuple = result.toJs({ create_proxies: false }) as [string, Uint8Array[]];
    return {
      metaJson: String(tuple[0]),
      jpegs: Array.from(tuple[1], (chunk) => toOwnedUint8Array(chunk)),
    };
  } finally {
    if (typeof result.destroy === 'function') result.destroy();
  }
}

async function directoryForPath(
  path: string,
  create: boolean,
): Promise<{ directory: any; filename: string }> {
  const root: any = await navigator.storage.getDirectory();
  const parts = path.split('/').filter(Boolean);
  const filename = parts.pop() as string;
  let directory = root;
  for (const part of parts) {
    directory = await directory.getDirectoryHandle(part, { create });
  }
  return { directory, filename };
}

async function writeBytesToOPFS(path: string, bytes: Uint8Array): Promise<void> {
  const { directory, filename } = await directoryForPath(path, true);
  const fileHandle = await directory.getFileHandle(filename, { create: true });
  const access = await fileHandle.createSyncAccessHandle();
  try {
    await access.truncate(0);
    let offset = 0;
    while (offset < bytes.byteLength) {
      const end = Math.min(offset + CHUNK_SIZE, bytes.byteLength);
      const chunk = bytes.subarray(offset, end);
      await access.write(chunk, { at: offset });
      offset = end;
    }
    await access.flush();
  } finally {
    await access.close();
  }
}

async function stageInput(jobId: string, file: File): Promise<File> {
  const path = `pixelpress/jobs/${jobId}/input.pdf`;
  const { directory, filename } = await directoryForPath(path, true);
  const fileHandle = await directory.getFileHandle(filename, { create: true });
  const access = await fileHandle.createSyncAccessHandle();
  let completed = false;
  try {
    await access.truncate(0);
    let offset = 0;
    while (offset < file.size) {
      const end = Math.min(offset + CHUNK_SIZE, file.size);
      const chunk = new Uint8Array(await file.slice(offset, end).arrayBuffer());
      await access.write(chunk, { at: offset });
      offset = end;
      send('progress', {
        id: jobId,
        progress:
          PROGRESS.stageStart +
          Math.round((offset / Math.max(file.size, 1)) * (PROGRESS.stageEnd - PROGRESS.stageStart)),
        message: 'Staging file in private browser storage',
      });
    }
    await access.flush();
    completed = true;
  } finally {
    await access.close();
    if (!completed) {
      try {
        await directory.removeEntry(filename);
      } catch {
        /* ignore */
      }
    }
  }
  return fileHandle.getFile();
}

async function persistMemFile(
  jobId: string,
  memPath: string,
  outputName: string,
  metadata: Record<string, unknown>,
  from: number = 96,
): Promise<{ size: number; opfsPath: string }> {
  send('progress', { id: jobId, progress: from, message: 'Saving result locally' });
  const extension = outputName.split('.').pop();
  const opfsPath = `pixelpress/jobs/${jobId}/output.${extension}`;
  const { directory, filename } = await directoryForPath(opfsPath, true);
  const fileHandle = await directory.getFileHandle(filename, { create: true });
  const access = await fileHandle.createSyncAccessHandle();
  const stream = pyodide.FS.open(memPath, 'r');
  const size: number = pyodide.FS.stat(memPath).size;
  const buffer = new Uint8Array(Math.min(CHUNK_SIZE, Math.max(size, 1)));
  try {
    await access.truncate(0);
    let offset = 0;
    while (offset < size) {
      const length = Math.min(buffer.byteLength, size - offset);
      const read = pyodide.FS.read(stream, buffer, 0, length, offset);
      await access.write(buffer.subarray(0, read), { at: offset });
      offset += read;
      send('progress', {
        id: jobId,
        progress: round1(from + (offset / Math.max(size, 1)) * (PROGRESS.outputEnd - from)),
        message: 'Saving result locally',
      });
    }
    await access.flush();
  } finally {
    pyodide.FS.close(stream);
    await access.close();
  }
  await writeBytesToOPFS(
    `pixelpress/jobs/${jobId}/metadata.json`,
    new TextEncoder().encode(
      JSON.stringify(
        Object.assign({}, metadata, {
          outputName,
          opfsPath,
          size,
          completedAt: Date.now(),
        }),
      ),
    ),
  );
  return { size, opfsPath };
}

async function deliverPdfResult({
  jobId,
  sourcePath,
  outputName,
  metadata,
  pages,
  textSummary,
  usedOriginal,
  opfsAvailable,
  progressFrom = 96,
}: {
  jobId: string;
  sourcePath: string;
  outputName: string;
  metadata: Record<string, unknown>;
  pages: number;
  textSummary: TextSummary | null;
  usedOriginal: boolean;
  opfsAvailable: boolean;
  /** Where the copy starts on the bar. Bailing out early leaves it the rest. */
  progressFrom?: number;
}): Promise<void> {
  if (opfsAvailable) {
    try {
      const persisted = await persistMemFile(jobId, sourcePath, outputName, metadata, progressFrom);
      send('done', {
        id: jobId,
        outputName,
        outputSize: persisted.size,
        opfsPath: persisted.opfsPath,
        pages,
        textSummary,
        usedOriginal,
      });
      return;
    } catch (error) {
      console.warn('Could not save result to browser storage:', error);
      send('warning', {
        id: jobId,
        message: "Couldn't save this file to browser storage. Download it before closing this tab.",
      });
    }
  }

  send('progress', { id: jobId, progress: progressFrom, message: 'Preparing download' });
  const bytes: Uint8Array = pyodide.FS.readFile(sourcePath);
  const transferable =
    bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength
      ? (bytes.buffer as ArrayBuffer)
      : (bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer);
  self.postMessage(
    {
      type: 'done',
      id: jobId,
      outputName,
      outputSize: bytes.byteLength,
      outputBuffer: transferable,
      pages,
      textSummary,
      usedOriginal,
    },
    [transferable],
  );
}

function mountInput(jobId: string, file: File): { mountPath: string; inputPath: string } {
  const mountPath = `/pixelpress-input-${jobId}`;
  pyodide.FS.mkdirTree(mountPath);
  pyodide.FS.mount(pyodide.FS.filesystems.WORKERFS, { files: [file] }, mountPath);
  return { mountPath, inputPath: `${mountPath}/${file.name}` };
}

function unmountInput(mountPath: string): void {
  try {
    pyodide.FS.unmount(mountPath);
  } catch {
    /* already gone */
  }
  try {
    pyodide.FS.rmdir(mountPath);
  } catch {
    /* already gone */
  }
}

function requestHelper(
  client: HelperClient,
  type: string,
  payload: Record<string, unknown>,
  transfer: Transferable[] = [],
): Promise<any> {
  return new Promise((resolve, reject) => {
    const requestId = client.nextRequestId++;
    client.pending.set(requestId, { resolve, reject });
    try {
      client.port.postMessage({ requestId, type, ...payload }, transfer);
    } catch (error) {
      client.pending.delete(requestId);
      reject(error instanceof Error ? error : new Error(safeMessage(error)));
    }
  });
}

async function openHelperForJob(
  client: HelperClient,
  job: { id: string; file: File; settingsJson: string },
): Promise<void> {
  if (!client.booted || client.openedJobId === job.id || client.openingJobId === job.id) return;
  client.openingJobId = job.id;
  try {
    await requestHelper(client, 'helper-open', {
      jobId: job.id,
      file: job.file,
      settingsJson: job.settingsJson,
    });
    if (activeHelperJob?.id === job.id) {
      client.openedJobId = job.id;
    }
  } catch {
    /* Helper stays unready for this job; coordinator + remaining helpers finish work. */
  } finally {
    if (client.openingJobId === job.id) {
      client.openingJobId = null;
    }
  }
}

function openReadyHelpers(job: { id: string; file: File; settingsJson: string }): void {
  activeHelperJob = job;
  for (const client of helperClients.values()) {
    if (client.booted) void openHelperForJob(client, job);
  }
}

function readyHelperCount(jobId: string): number {
  let count = 0;
  for (const client of helperClients.values()) {
    if (client.booted && client.openedJobId === jobId) count += 1;
  }
  return count;
}

async function closeHelpersForJob(jobId: string): Promise<void> {
  if (activeHelperJob?.id === jobId) {
    activeHelperJob = null;
  }
  const closings: Promise<unknown>[] = [];
  for (const client of helperClients.values()) {
    if (client.openedJobId === jobId || client.openingJobId === jobId) {
      client.openedJobId = null;
      client.openingJobId = null;
      closings.push(requestHelper(client, 'helper-close', { jobId }).catch(() => {}));
    }
  }
  await Promise.all(closings);
}

function dropHelperClient(helperId: number, reason: string): void {
  const client = helperClients.get(helperId);
  if (!client) return;
  helperClients.delete(helperId);
  try {
    client.port.close();
  } catch {
    /* ignore */
  }
  client.pending.forEach(({ reject }) => reject(new Error(reason)));
  client.pending.clear();
}

function attachHelperPort(helperId: number, port: MessagePort): void {
  dropHelperClient(helperId, 'Replaced helper worker');
  const client: HelperClient = {
    id: helperId,
    port,
    booted: false,
    openedJobId: null,
    openingJobId: null,
    nextRequestId: 1,
    pending: new Map(),
  };
  helperClients.set(helperId, client);
  port.onmessage = (event: MessageEvent<any>) => {
    const message = event.data;
    if (!message) return;
    if (message.type === 'helper-ready') {
      client.booted = true;
      if (activeHelperJob) void openHelperForJob(client, activeHelperJob);
      return;
    }
    if (message.type === 'helper-boot-error') {
      dropHelperClient(helperId, message.error || 'Helper boot failed');
      send('terminate-helper', { helperId });
      return;
    }
    const pending = client.pending.get(message.requestId);
    if (!pending) return;
    client.pending.delete(message.requestId);
    if (message.ok) {
      pending.resolve(message);
    } else {
      const error = new Error(message.error || 'Helper request failed');
      (error as any).isBoundsTrap = Boolean(message.isBoundsTrap);
      pending.reject(error);
    }
  };
}

function setupHelperPort(port: MessagePort): void {
  helperPort = port;
  port.onmessage = async (event: MessageEvent<any>) => {
    const message = event.data;
    if (!message || typeof message.requestId !== 'number') return;
    const { requestId, type } = message;
    try {
      if (type === 'helper-open') {
        const { jobId, file, settingsJson } = message;
        const mounted = mountInput(jobId, file);
        helperMountedPaths.set(jobId, mounted.mountPath);
        callPython('pp_open_helper', jobId, mounted.inputPath, settingsJson);
        port.postMessage({ requestId, ok: true });
        return;
      }
      if (type === 'helper-flatten-page') {
        const { jobId, pageIndex, restoreText, planJson } = message;
        const built = callPythonFlattenStandalone(jobId, pageIndex, restoreText, planJson ?? null);
        const buffers = built.jpegs.map((arr) => arr.buffer as ArrayBuffer);
        port.postMessage(
          { requestId, ok: true, metaJson: built.metaJson, jpegs: built.jpegs },
          buffers,
        );
        return;
      }
      if (type === 'helper-rewrite-image') {
        const { jobId, infoJson, dpi, quality } = message;
        const pdfBytes = callPythonBytes('pp_build_image_candidate', jobId, infoJson, dpi, quality);
        if (pdfBytes) {
          port.postMessage({ requestId, ok: true, pdfBytes }, [pdfBytes.buffer as ArrayBuffer]);
        } else {
          port.postMessage({ requestId, ok: true, pdfBytes: null });
        }
        return;
      }
      if (type === 'helper-close') {
        const { jobId } = message;
        try {
          callPython('pp_close', jobId);
        } finally {
          const mountPath = helperMountedPaths.get(jobId);
          if (mountPath) {
            helperMountedPaths.delete(jobId);
            unmountInput(mountPath);
          }
        }
        port.postMessage({ requestId, ok: true });
        return;
      }
      throw new Error(`Unknown helper command: ${String(type)}`);
    } catch (error) {
      port.postMessage({
        requestId,
        ok: false,
        error: safeMessage(error),
        isBoundsTrap: isRuntimeBoundsTrap(error),
      });
    }
  };
  if (helperBooted) {
    port.postMessage({ type: 'helper-ready' });
  }
}

async function getOCRWorkers(
  jobId: string,
  progressAt: number,
  progressTo: number,
  language: ResolvedSettings['ocrLanguage'],
  desiredCount: number,
): Promise<any[]> {
  const languageLabel = OCR_LANGUAGE_LABELS[language];
  if (!createOCRWorker) {
    sendEstimate(
      jobId,
      progressAt,
      round1(progressAt + (progressTo - progressAt) * 0.2),
      1500,
      `Loading the ${languageLabel} text recognition model for the first time`,
    );
    const tesseractModule: any = await import(/* @vite-ignore */ TESSERACT_URL);
    const tesseractAPI = tesseractModule.default || tesseractModule;
    createOCRWorker = tesseractAPI.createWorker || tesseractModule.createWorker;
    if (typeof createOCRWorker !== 'function') {
      throw new Error('The text recognition module loaded without a createWorker API.');
    }
  } else if (ocrWorkers.length < desiredCount) {
    sendEstimate(
      jobId,
      progressAt,
      progressTo,
      800,
      `Starting ${languageLabel} text recognition`,
    );
  }
  const makeWorker = (slot: number) =>
    createOCRWorker!(language, 1, {
      logger(message: any) {
        if (ocrInitProgress && slot === 0) {
          const initFrac = ocrInitFraction(String(message.status ?? ''), Number(message.progress));
          if (initFrac !== null) {
            send('progress', {
              id: ocrInitProgress.jobId,
              progress: round1(
                ocrInitProgress.from + initFrac * (ocrInitProgress.to - ocrInitProgress.from),
              ),
              message: `Loading the ${ocrInitProgress.languageLabel} text recognition model`,
            });
            return;
          }
        }
        if (!ocrPoolProgress || message.status !== 'recognizing text') return;
        const slotInfo = ocrPoolProgress.activeBySlot.get(slot);
        if (!slotInfo) return;
        slotInfo.progress = Number(message.progress) || 0;
        let inFlight = 0;
        ocrPoolProgress.activeBySlot.forEach((entry) => {
          inFlight += entry.progress;
        });
        const fraction =
          (ocrPoolProgress.completedTiles + inFlight) / Math.max(ocrPoolProgress.totalTiles, 1);
        const progress = round1(
          ocrPoolProgress.from + fraction * (ocrPoolProgress.to - ocrPoolProgress.from),
        );
        send('progress', {
          id: ocrPoolProgress.jobId,
          progress,
          message: `Reading text · page ${slotInfo.page + 1} of ${slotInfo.pages}`,
        });
      },
    });

  ocrInitProgress = { jobId, from: progressAt, to: progressTo, languageLabel };
  try {
    // Boot the first worker first so the language model is cached before parallel workers initialize.
    if (ocrWorkers.length === 0 && desiredCount > 0) {
      ocrWorkers.push(await makeWorker(0));
    }
    if (ocrWorkers.length < desiredCount) {
      const extras = await Promise.all(
        Array.from({ length: desiredCount - ocrWorkers.length }, (_, offset) =>
          makeWorker(ocrWorkers.length + offset),
        ),
      );
      ocrWorkers.push(...extras);
    }
  } finally {
    ocrInitProgress = null;
  }
  return ocrWorkers.slice(0, desiredCount);
}

async function terminateOCR(): Promise<void> {
  ocrPoolProgress = null;
  if (ocrWorkers.length) {
    await Promise.all(
      ocrWorkers.map(async (worker) => {
        try {
          await worker.terminate();
        } catch {
          /* ignore */
        }
      }),
    );
    ocrWorkers = [];
  }
}

interface ProcessRequest {
  id: string;
  file: File;
  settings: ResolvedSettings;
  fallbacks?: WorkerFallback[];
}

interface ParallelImageGroup {
  groupIndex: number;
  info: {
    xref: number;
    sourceXref?: number;
    page: number;
    smask: number;
    sourceSmask?: number;
    dpi: number;
    pixels: number;
    shared_mask?: boolean;
  };
  duplicateXrefs: number[];
}

async function processJob({ id, file, settings, fallbacks = [] }: ProcessRequest): Promise<void> {
  const opfsAvailable = Boolean(
    self.isSecureContext && navigator.storage && navigator.storage.getDirectory,
  );
  let mounted: { mountPath: string; inputPath: string } | null = null;
  let outputPath = '';
  let staged = false;
  let fatalRiskPhase: FatalRiskPhase = null;
  let runtimeTrapped = false;
  const settingsJson = JSON.stringify(settings);
  try {
    send('progress', { id, progress: PROGRESS.stageStart, message: 'Preparing local workspace' });
    if (fallbacks.includes('skip-ocr')) {
      send('warning', {
        id,
        message:
          'The PDF engine could not render a page for text recognition, so this retry continues without adding searchable text.',
      });
    } else if (fallbacks.includes('skip-image-optimization')) {
      send('warning', {
        id,
        message:
          'The PDF engine could not safely rewrite embedded images, so this retry uses structural compression only.',
      });
    }
    let readableFile = file;
    let opened: any;
    try {
      sendEstimate(
        id,
        PROGRESS.stageStart,
        PROGRESS.stageEnd,
        estimateOpenMs(file.size),
        'Opening PDF',
      );
      mounted = mountInput(id, readableFile);
      opened = JSON.parse(callPython('pp_open', id, mounted.inputPath, settingsJson));
    } catch (directError) {
      if (mounted) {
        unmountInput(mounted.mountPath);
        mounted = null;
      }
      if (!opfsAvailable) throw directError;
      try {
        readableFile = await stageInput(id, file);
        staged = true;
      } catch (stageError) {
        send('warning', {
          id,
          message: `Private storage was unavailable, continuing in memory: ${safeMessage(stageError)}`,
        });
        throw directError;
      }
      send('progress', { id, progress: PROGRESS.stageEnd, message: 'Opening PDF' });
      mounted = mountInput(id, readableFile);
      opened = JSON.parse(callPython('pp_open', id, mounted.inputPath, settingsJson));
    }
    const pages: number = opened.pages;
    if (!pages) throw new Error('This PDF has no pages.');
    send('progress', { id, progress: PROGRESS.stageEnd, message: 'Inspecting PDF' });

    outputPath = `/tmp/pixelpress-${id}.pdf`;
    const baseName = file.name.replace(/\.pdf$/i, '') || 'document';
    const outputName = `${baseName}-pixelpress.pdf`;
    const textSummary = { nativePages: 0, rebuiltPages: 0, ocrPages: 0, imageOnlyPages: 0 };
    const documentFeatures = {
      signed: Boolean(opened.forceOriginal),
      forms: Boolean(opened.hasForms),
      annotations: Boolean(opened.hasAnnotations),
      links: Boolean(opened.hasLinks),
      tagged: Boolean(opened.tagged),
    };
    const deliverOriginal = async (message: string): Promise<void> => {
      if (opened.oversizedPages?.length) {
        message += " Some pages exceed Acrobat's 200-inch limit and were left unchanged.";
      }
      send('warning', { id, message });
      const metadata = {
        originalName: file.name,
        originalSize: file.size,
        settings,
        textSummary: null,
        usedOriginal: true,
        warning: message,
      };
      await deliverPdfResult({
        jobId: id,
        sourcePath: mounted!.inputPath,
        outputName,
        metadata,
        pages,
        textSummary: null,
        usedOriginal: true,
        opfsAvailable,
        progressFrom: PROGRESS.analysisEnd,
      });
    };
    const preserveOriginal =
      opened.forceOriginal ||
      (settings.strategy !== 'flatten' && opened.preserveStructure);
    if (preserveOriginal) {
      const protectedFeatures = [
        opened.forceOriginal && 'a protected signature',
        opened.hasForms && 'interactive forms',
        opened.hasAnnotations && 'annotations',
      ].filter((feature): feature is string => Boolean(feature));
      const formatList = (items: string[]): string =>
        items.length <= 1
          ? (items[0] ?? '')
          : items.length === 2
            ? `${items[0]} and ${items[1]}`
            : `${items.slice(0, -1).join(', ')}, and ${items[items.length - 1]}`;
      const documentReason = `Kept the original because it contains ${formatList(protectedFeatures)}.`;
      send('strategy-debug', {
        id,
        report: {
          requestedStrategy: settings.strategy,
          documentAction: 'keep-original',
          documentReason,
          documentFeatures,
          thresholds: AUTO_STRATEGY_THRESHOLDS,
          pages: [],
        },
      });
      const userMessage = opened.forceOriginal
        ? documentReason
        : `${documentReason} Choose Flatten explicitly to remove interactivity.`;
      await deliverOriginal(userMessage);
      return;
    }

    const hardwareConcurrency = navigator.hardwareConcurrency || 2;
    const deviceMemory = (navigator as any).deviceMemory as number | undefined;
    if (pages >= 4 || file.size >= 15 * 1024 * 1024) {
      const prewarmCount = planHelperWorkers({
        hardwareConcurrency,
        deviceMemory,
        workUnits: Math.max(pages, 8),
        minWorkUnits: 4,
      });
      if (prewarmCount > 0) {
        send('ensure-helpers', { count: prewarmCount });
        openReadyHelpers({ id, file: readableFile, settingsJson });
      }
    }

    const analysisLoopEnd =
      settings.strategy === 'auto' ? PROGRESS.analysisLoopEnd : PROGRESS.analysisEnd;
    const analyses: PageAnalysis[] = [];
    for (let page = 0; page < pages; page += 1) {
      send('progress', {
        id,
        progress: round1(
          PROGRESS.analysisStart +
            ((page + 1) / pages) * (analysisLoopEnd - PROGRESS.analysisStart),
        ),
        message: `Checking searchable text · page ${page + 1} of ${pages}`,
      });
      const analysis = JSON.parse(
        callPython('pp_analyze_page', id, page, settings.strategy === 'auto'),
      ) as PageAnalysis;
      analyses.push(analysis);
    }

    const flattenPlanJsons = new Map<number, string>();
    const initialDecisions = analyses.map((analysis) =>
      explainPageStrategy(settings.strategy, analysis),
    );
    const autoFlattenCandidates =
      settings.strategy === 'auto'
        ? initialDecisions
            .map((decision, page) => (decision.strategy === 'flatten' ? page : -1))
            .filter((page) => page >= 0)
        : [];
    const planRanges = weightedRanges(
      PROGRESS.analysisLoopEnd,
      PROGRESS.analysisEnd,
      autoFlattenCandidates.map(() => 1),
    );
    const pageDecisions = [...initialDecisions];
    autoFlattenCandidates.forEach((page, index) => {
      const [planStart, planEnd] = planRanges[index];
      const planMessage = `Planning layout · page ${page + 1} of ${pages}`;
      sendEstimate(id, planStart, planEnd, 350, planMessage);
      const planJson = String(callPython('pp_plan_flatten_page', id, page, true));
      const plan = JSON.parse(planJson);
      if (plan.tiles === 1) {
        flattenPlanJsons.set(page, planJson);
      } else {
        pageDecisions[page] = {
          ...pageDecisions[page],
          strategy: 'optimize' as const,
          reason: `Preserved native detail because flattening at ${Math.round(plan.dpi)} DPI would require ${plan.tiles} regions (${plan.width} × ${plan.height} pixels).`,
        };
      }
      send('progress', { id, progress: planEnd, message: planMessage });
    });
    const pageStrategies = pageDecisions.map((decision) => decision.strategy);
    const needsOcr = analyses.map(
      (analysis) => settings.recognizeText && !fallbacks.includes('skip-ocr') && !analysis.usable,
    );
    const nativePages = pageStrategies
      .map((strategy, page) => ({ strategy, page }))
      .filter(({ strategy }) => strategy === 'optimize')
      .map(({ page }) => page);
    const allNative = nativePages.length === pages;
    const lastOriginalPage = nativePages.at(-1) ?? -1;
    const documentReason =
      settings.strategy === 'auto'
        ? allNative && opened.tagged
          ? 'Auto preserved every page in place to keep tagged accessibility structure while optimising embedded images.'
          : 'Auto evaluated every page against the vector-heavy thresholds.'
        : allNative && opened.tagged
          ? 'Preserved every page in place to keep tagged accessibility structure while optimising embedded images.'
          : `Every page follows the explicitly selected ${settings.strategy} strategy; OCR adds a separate text layer when needed.`;
    send('strategy-debug', {
      id,
      report: {
        requestedStrategy: settings.strategy,
        documentAction: 'analyze-pages',
        documentReason,
        documentFeatures,
        thresholds: AUTO_STRATEGY_THRESHOLDS,
        pages: pageDecisions.map((decision, page) => ({
          page: page + 1,
          decision: decision.strategy,
          finalAction: needsOcr[page] ? 'ocr' : decision.strategy,
          reason: needsOcr[page]
            ? `OCR adds text because page ${page + 1} has no usable selectable text. ${decision.reason}`
            : decision.reason,
          usableText: analyses[page].usable,
          characters: analyses[page].characters,
          words: analyses[page].words,
          largestImageCoveragePercent: round1(analyses[page].imageCoverage * 100),
          contentStreamBytes: analyses[page].contentBytes,
          protected: analyses[page].protected,
          checks: decision.checks,
        })),
      },
    });
    if (opened.preserveStructure && settings.strategy === 'flatten') {
      send('warning', {
        id,
        message: 'Flattening preserves appearance but makes forms and annotations non-interactive.',
      });
    }
    if (allNative) {
      callPython('pp_preserve_in_place', id);
    }

    // Now that every page's branch is known, the per-page pass and finalisation
    // can be sized against each other, while reserving a guaranteed minimum save
    // slice so `save(garbage=4)` never collapses to 0% width on large jobs.
    const processingEnd = computeOutputStart(file.size);
    const flattenPages = pageStrategies
      .map((strategy, page) => ({ strategy, page }))
      .filter(({ strategy }) => strategy === 'flatten')
      .map(({ page }) => page);
    const ocrPageIndices = needsOcr
      .map((needed, page) => (needed ? page : -1))
      .filter((page) => page >= 0);
    const buildEta = pageStrategies.reduce(
      (total, strategy) =>
        total + (strategy === 'flatten' ? ETA.flattenPage : allNative ? 0 : ETA.preservePage),
      0,
    );
    const ocrEta = ocrPageIndices.length * ETA.ocrPage;
    const pagesEta = buildEta + ocrEta;

    const saveEstimateInput = {
      fileBytes: file.size,
      pages,
      nativePages: nativePages.length,
      flattenedPages: flattenPages.length,
    };
    const acrobatEta = opened.oversizedPages?.length ? estimateAcrobatFitMs(saveEstimateInput) : 0;
    const writeEta = estimateSaveMs(saveEstimateInput);
    const verifyEta = estimateVerifyMs(saveEstimateInput);
    const saveTotalEta = acrobatEta + writeEta + verifyEta;
    const hasImagePass = nativePages.length > 0 && !fallbacks.includes('skip-image-optimization');
    const finalizeEta =
      saveTotalEta + (hasImagePass ? ETA.nativeBase + ETA.imagePerImage * nativePages.length : 0);
    const minSaveBand = Math.min(12, Math.max(8, (processingEnd - PROGRESS.pagesStart) * 0.12));
    const [pagesEnd] = splitBandWithMinimums(
      PROGRESS.pagesStart,
      processingEnd,
      [pagesEta, finalizeEta],
      [0, minSaveBand],
    );
    const [buildEnd] = splitBand(PROGRESS.pagesStart, pagesEnd, [buildEta, ocrEta]);

    if (flattenPages.length >= 4) {
      const helperCount = planHelperWorkers({
        hardwareConcurrency,
        deviceMemory,
        workUnits: flattenPages.length,
        minWorkUnits: 4,
      });
      if (helperCount > 0) {
        send('ensure-helpers', { count: helperCount });
        openReadyHelpers({ id, file: readableFile, settingsJson });
      }
      let nextCommitPage = 0;
      let flattenedCompleted = 0;
      const completedFlatten = new Map<number, { metaJson: string; jpegs: Uint8Array[] }>();
      const flushReadyPages = () => {
        while (nextCommitPage < pages) {
          if (pageStrategies[nextCommitPage] !== 'flatten') {
            if (!allNative) {
              callPython(
                'pp_copy_original_page',
                id,
                nextCommitPage,
                nextCommitPage === lastOriginalPage,
              );
            }
            if (!needsOcr[nextCommitPage]) {
              if (analyses[nextCommitPage].usable) textSummary.nativePages += 1;
              else textSummary.imageOnlyPages += 1;
            }
            nextCommitPage += 1;
            continue;
          }
          const built = completedFlatten.get(nextCommitPage);
          if (!built) break;
          completedFlatten.delete(nextCommitPage);
          callPython('pp_insert_flattened_page', id, nextCommitPage, built.metaJson, built.jpegs);
          if (!needsOcr[nextCommitPage]) {
            if (analyses[nextCommitPage].usable) textSummary.rebuiltPages += 1;
            else textSummary.imageOnlyPages += 1;
          }
          nextCommitPage += 1;
        }
      };

      flushReadyPages();
      const flattenHelpers = new Map<number, PoolHelper<number, { metaJson: string; jpegs: Uint8Array[] }>>();
      const getFlattenHelpers = () => {
        for (const client of helperClients.values()) {
          if (!flattenHelpers.has(client.id)) {
            flattenHelpers.set(client.id, {
              id: client.id,
              isReady: () =>
                client.booted && client.openedJobId === id && helperClients.has(client.id),
              run: async (pageIndex) => {
                const reply = await requestHelper(client, 'helper-flatten-page', {
                  jobId: id,
                  pageIndex,
                  restoreText: analyses[pageIndex].usable,
                  planJson: flattenPlanJsons.get(pageIndex) ?? null,
                });
                return { metaJson: reply.metaJson, jpegs: reply.jpegs };
              },
            });
          }
        }
        return flattenHelpers.values();
      };

      const firstFlattenEnd = round1(
        PROGRESS.pagesStart + (buildEnd - PROGRESS.pagesStart) / flattenPages.length,
      );
      sendEstimate(
        id,
        PROGRESS.pagesStart,
        firstFlattenEnd,
        ETA.flattenPage,
        `Flattening · 0 of ${flattenPages.length} vector pages`,
      );
      await runDynamicPool(flattenPages, {
        helpers: getFlattenHelpers,
        runLocal: async (pageIndex) =>
          callPythonFlattenStandalone(
            id,
            pageIndex,
            analyses[pageIndex].usable,
            flattenPlanJsons.get(pageIndex) ?? null,
          ),
        onHelperError: (helper, error) => {
          if ((error as any)?.isBoundsTrap) {
            dropHelperClient(helper.id, 'Helper WASM trap');
            send('terminate-helper', { helperId: helper.id });
          }
        },
        onResult: (pageIndex, built) => {
          completedFlatten.set(pageIndex, built);
          flushReadyPages();
          flattenedCompleted += 1;
          const donePos = round1(
            PROGRESS.pagesStart +
              (flattenedCompleted / flattenPages.length) * (buildEnd - PROGRESS.pagesStart),
          );
          const label = `Flattening · ${flattenedCompleted} of ${flattenPages.length} vector pages`;
          send('progress', { id, progress: donePos, message: label });
          if (flattenedCompleted < flattenPages.length) {
            const nextPos = round1(
              PROGRESS.pagesStart +
                ((flattenedCompleted + 1) / flattenPages.length) * (buildEnd - PROGRESS.pagesStart),
            );
            const activeWorkers = 1 + readyHelperCount(id);
            sendEstimate(
              id,
              donePos,
              nextPos,
              Math.max(400, ETA.flattenPage / Math.max(1, activeWorkers)),
              label,
            );
          }
        },
      });
      flushReadyPages();
    } else {
      const pageWeights = pageStrategies.map((strategy) =>
        strategy === 'flatten' ? ETA.flattenPage : allNative ? 0 : ETA.preservePage,
      );
      const pageRanges = weightedRanges(PROGRESS.pagesStart, buildEnd, pageWeights);
      for (let page = 0; page < pages; page += 1) {
        const analysis = analyses[page];
        const flattened = pageStrategies[page] === 'flatten';
        const [pageStart, pageEnd] = pageRanges[page];
        if (flattened) {
          // A single huge page can be dozens of tiles, so the bar advances per
          // tile rather than per page — otherwise it sits still for minutes.
          const label = `Flattening · page ${page + 1} of ${pages}`;
          send('progress', { id, progress: pageStart, message: label });
          const flatten = JSON.parse(callPython('pp_begin_flatten_page', id, page));
          const tileRanges = weightedRanges(
            pageStart,
            pageEnd,
            Array.from({ length: Math.max(1, flatten.tiles) }, () => 1),
          );
          for (let tile = 0; tile < flatten.tiles; tile += 1) {
            const [tileStart, tileEnd] = tileRanges[tile];
            const tileMessage =
              `${label} · ${Math.round(flatten.dpi)} DPI` +
              (flatten.tiles > 1 ? ` · region ${tile + 1} of ${flatten.tiles}` : '');
            sendEstimate(
              id,
              tileStart,
              tileEnd,
              Math.max(300, ETA.flattenPage / Math.max(1, flatten.tiles)),
              tileMessage,
            );
            callPython('pp_flatten_tile', id, tile);
            send('progress', { id, progress: tileEnd, message: tileMessage });
          }
          callPython('pp_finish_flatten_page', id, analysis.usable);
          if (!needsOcr[page]) {
            if (analysis.usable) textSummary.rebuiltPages += 1;
            else textSummary.imageOnlyPages += 1;
          }
        } else {
          if (!allNative) {
            send('progress', {
              id,
              progress: pageEnd,
              message: `Preserving · page ${page + 1} of ${pages}`,
            });
            callPython('pp_copy_original_page', id, page, page === lastOriginalPage);
          }
          if (!needsOcr[page]) {
            if (analysis.usable) textSummary.nativePages += 1;
            else textSummary.imageOnlyPages += 1;
          }
        }
      }
    }

    if (ocrPageIndices.length > 0) {
      send('progress', {
        id,
        progress: buildEnd,
        message: 'Preparing pages for text recognition',
      });
      const remainingTiles = new Map<number, number>();
      const tileTasks: Array<{ page: number; tile: number; dpi: number }> = [];
      for (const page of ocrPageIndices) {
        fatalRiskPhase = 'ocr-render';
        const plan = JSON.parse(callPython('pp_begin_ocr', id, page, OCR_RENDER_DPI));
        fatalRiskPhase = null;
        remainingTiles.set(page, plan.tiles);
        for (let tile = 0; tile < plan.tiles; tile += 1) {
          tileTasks.push({ page, tile, dpi: Number(plan.dpi) });
        }
      }
      const ocrConcurrency = planOcrConcurrency({
        hardwareConcurrency,
        deviceMemory,
        ocrTasks: tileTasks.length,
      });
      const needsOcrInit = !createOCRWorker || ocrWorkers.length < ocrConcurrency;
      const ocrInitEnd = needsOcrInit
        ? round1(buildEnd + Math.min(4, (pagesEnd - buildEnd) * 0.12))
        : buildEnd;
      const recognizers = await getOCRWorkers(
        id,
        buildEnd,
        ocrInitEnd,
        settings.ocrLanguage,
        ocrConcurrency,
      );
      const totalTiles = Math.max(tileTasks.length, 1);
      ocrPoolProgress = {
        jobId: id,
        from: ocrInitEnd,
        to: pagesEnd,
        totalTiles,
        completedTiles: 0,
        activeBySlot: new Map(),
      };
      const lastDpiBySlot = new Array<number>(recognizers.length).fill(-1);
      const runOcrWorkerLoop = async (slot: number): Promise<void> => {
        const recognizer = recognizers[slot];
        while (tileTasks.length > 0) {
          const task = tileTasks.shift()!;
          if (lastDpiBySlot[slot] !== task.dpi) {
            await recognizer.setParameters({ user_defined_dpi: String(task.dpi) });
            lastDpiBySlot[slot] = task.dpi;
          }
          fatalRiskPhase = 'ocr-render';
          const imageBytes = callPythonBytes('pp_render_ocr_tile', id, task.tile, null, task.page);
          fatalRiskPhase = null;
          if (!imageBytes) {
            throw new Error(`Could not render page ${task.page + 1} for text recognition.`);
          }
          ocrPoolProgress?.activeBySlot.set(slot, {
            page: task.page,
            pages,
            progress: 0,
          });
          const result = await recognizer.recognize(
            imageBytes,
            { pdfTitle: file.name, pdfTextOnly: true },
            { pdf: true, text: true },
          );
          ocrPoolProgress?.activeBySlot.delete(slot);
          if (!result.data.pdf) {
            throw new Error('Text recognition did not produce a searchable text layer.');
          }
          callPython('pp_append_ocr_tile', id, task.tile, new Uint8Array(result.data.pdf), task.page);
          if (ocrPoolProgress) {
            ocrPoolProgress.completedTiles += 1;
            send('progress', {
              id,
              progress: round1(
                ocrInitEnd +
                  (ocrPoolProgress.completedTiles / totalTiles) * (pagesEnd - ocrInitEnd),
              ),
              message: `Reading text · page ${task.page + 1} of ${pages}`,
            });
          }
          const left = (remainingTiles.get(task.page) ?? 1) - 1;
          remainingTiles.set(task.page, left);
          if (left === 0) {
            const wordsAdded = Number(callPython('pp_finish_ocr', id, task.page));
            if (wordsAdded > 0) {
              textSummary.ocrPages += 1;
            } else {
              textSummary.imageOnlyPages += 1;
              send('warning', { id, message: `No text could be recognised on page ${task.page + 1}.` });
            }
          }
        }
      };
      try {
        await Promise.all(
          Array.from(
            { length: Math.min(recognizers.length, Math.max(1, tileTasks.length)) },
            (_, slot) => runOcrWorkerLoop(slot),
          ),
        );
      } finally {
        ocrPoolProgress = null;
      }
    }
    if (opened.hasLinks) {
      const links = JSON.parse(callPython('pp_copy_rebuilt_links', id));
      if (links.warning) send('warning', { id, message: links.warning });
    }
    const optimiseLabel = pageStrategies.every((strategy) => strategy === 'flatten')
      ? 'Optimising flattened PDF'
      : 'Optimising PDF structure and embedded resources';
    // Only preserved pages carry embedded images worth reworking; a fully
    // flattened document has already been re-encoded page by page. OCR is text-only.
    const imageDpi =
      nativePages.length > 0 && !fallbacks.includes('skip-image-optimization')
        ? IMAGE_DETAIL_TARGETS[settings.imageDetail]
        : null;
    const finalizeSpan = Math.max(0, processingEnd - pagesEnd);
    const scanCap = imageDpi ? FINALIZE_SCAN_MAX_BAND : FINALIZE_SCAN_NO_IMAGE_MAX_BAND;
    const scanEnd = round1(pagesEnd + Math.min(scanCap, finalizeSpan * FINALIZE_SCAN_SHARE));
    sendEstimate(
      id,
      pagesEnd,
      scanEnd,
      ETA.nativeBase + (imageDpi ? ETA.preservePage * pages : 0),
      imageDpi ? 'Scanning embedded images' : optimiseLabel,
    );
    fatalRiskPhase = imageDpi ? 'image-optimization' : null;
    const plan = JSON.parse(callPython('pp_begin_finalize', id, imageDpi));
    // Every supported raster is rewritten individually; Acrobat fit, save, and verify run as staged estimates.
    const plannedImages = Number(plan.images) || 0;
    const imagePixels: number[] = Array.isArray(plan.imagePixels)
      ? plan.imagePixels.map((value: unknown) => Number(value) || 0)
      : [];
    const imageGroups =
      plannedImages >= 6
        ? (JSON.parse(callPython('pp_prepare_parallel_images', id)) as ParallelImageGroup[])
        : null;
    const imagesEta = plannedImages * ETA.imagePerImage;
    const minSaveWidth = Math.min(minSaveBand, Math.max(0, processingEnd - scanEnd));
    const [imagesEnd] = splitBandWithMinimums(
      scanEnd,
      processingEnd,
      [imagesEta, saveTotalEta],
      [0, minSaveWidth],
    );
    send('progress', {
      id,
      progress: scanEnd,
      message:
        plannedImages > 0
          ? `Optimising ${plannedImages} embedded ${plannedImages === 1 ? 'image' : 'images'}`
          : optimiseLabel,
    });
    const imgHelperCount = imageGroups
      ? planHelperWorkers({
          hardwareConcurrency,
          deviceMemory,
          workUnits: imageGroups.length,
          minWorkUnits: 6,
        })
      : 0;
    if (imageGroups && imgHelperCount > 0 && imageGroups.length >= 6) {
      send('ensure-helpers', { count: imgHelperCount });
      openReadyHelpers({ id, file: readableFile, settingsJson });
      let completedGroups = 0;
      let completedImages = 0;
      let completedWeight = 0;
      let imageAborted = false;
      const groupWeights = imageGroups.map((group) => imageProgressWeight(group.info.pixels));
      const totalWeight = Math.max(
        1,
        groupWeights.reduce((sum, weight) => sum + weight, 0),
      );
      const firstImageEnd = round1(
        scanEnd + (groupWeights[0] / totalWeight) * (imagesEnd - scanEnd),
      );
      sendEstimate(
        id,
        scanEnd,
        firstImageEnd,
        Math.max(400, ETA.imagePerImage),
        `Optimising ${plannedImages} embedded images`,
      );
      const imageHelpers = new Map<number, PoolHelper<ParallelImageGroup, Uint8Array | null>>();
      const getImageHelpers = () => {
        for (const client of helperClients.values()) {
          if (!imageHelpers.has(client.id)) {
            imageHelpers.set(client.id, {
              id: client.id,
              isReady: () =>
                client.booted && client.openedJobId === id && helperClients.has(client.id),
              run: async (group) => {
                const reply = await requestHelper(client, 'helper-rewrite-image', {
                  jobId: id,
                  infoJson: JSON.stringify(group.info),
                  dpi: imageDpi,
                  quality: settings.jpegQuality,
                });
                return reply.pdfBytes ?? null;
              },
            });
          }
        }
        return imageHelpers.values();
      };

      await runDynamicPool(imageGroups, {
        helpers: getImageHelpers,
        shouldAbort: () => imageAborted,
        runLocal: async (group) => {
          try {
            return callPythonBytes(
              'pp_build_image_candidate',
              id,
              JSON.stringify(group.info),
              imageDpi,
              settings.jpegQuality,
            );
          } catch (error) {
            if (!isRuntimeBoundsTrap(error)) {
              if (!imageAborted) {
                imageAborted = true;
                callPython('pp_handle_image_error', id, safeMessage(error));
              }
              return null;
            }
            throw error;
          }
        },
        onHelperError: (helper, error) => {
          const msg = safeMessage(error);
          if (msg.includes('Bad PatternType')) {
            if (!imageAborted) {
              imageAborted = true;
              callPython('pp_handle_image_error', id, msg);
            }
            return;
          }
          if ((error as any)?.isBoundsTrap) {
            dropHelperClient(helper.id, 'Helper WASM trap');
            send('terminate-helper', { helperId: helper.id });
          }
        },
        onResult: (group, pdfBytes) => {
          if (imageAborted) return;
          try {
            if (pdfBytes) {
              callPython(
                'pp_apply_built_image',
                id,
                group.info.xref,
                JSON.stringify(group.duplicateXrefs),
                pdfBytes,
              );
            }
          } catch (error) {
            if (!isRuntimeBoundsTrap(error)) {
              if (!imageAborted) {
                imageAborted = true;
                callPython('pp_handle_image_error', id, safeMessage(error));
              }
              return;
            }
            throw error;
          }
          completedGroups += 1;
          completedImages += 1 + group.duplicateXrefs.length;
          completedWeight +=
            groupWeights[group.groupIndex] ?? imageProgressWeight(group.info.pixels);
          const donePos = round1(
            scanEnd + Math.min(1, completedWeight / totalWeight) * (imagesEnd - scanEnd),
          );
          const message = `Recompressing · image ${Math.min(completedImages, plannedImages)} of ${plannedImages}`;
          send('progress', { id, progress: donePos, message });
          if (completedGroups < imageGroups.length && !imageAborted) {
            const remainingGroups = imageGroups.length - completedGroups;
            const nextPos = round1(donePos + ((imagesEnd - donePos) / remainingGroups) * 0.85);
            const activeWorkers = 1 + readyHelperCount(id);
            sendEstimate(
              id,
              donePos,
              nextPos,
              Math.max(350, ETA.imagePerImage / Math.max(1, activeWorkers)),
              message,
            );
          }
        },
      });
    } else if (plannedImages > 0) {
      const imageWeights = Array.from({ length: plannedImages }, (_, index) =>
        imageProgressWeight(imagePixels[index] ?? 0),
      );
      const imageRanges = weightedRanges(scanEnd, imagesEnd, imageWeights);
      for (let image = 0; image < plannedImages; image += 1) {
        const [imgStart, imgEnd] = imageRanges[image];
        const imgMessage = `Recompressing · image ${image + 1} of ${plannedImages}`;
        sendEstimate(
          id,
          imgStart,
          imgEnd,
          Math.max(200, Math.round(ETA.imagePerImage * (imageWeights[image] / 1_500_000))),
          imgMessage,
        );
        // A failure discards the rest of the plan, so stepping further would
        // report images that are no longer going to be touched.
        if (JSON.parse(callPython('pp_optimize_image', id, image)).stopped) break;
        send('progress', { id, progress: imgEnd, message: imgMessage });
      }
    }
    const saveBand = Math.max(0, processingEnd - imagesEnd);
    const [acrobatEnd, writeEnd] = splitBandWithMinimums(
      imagesEnd,
      processingEnd,
      [acrobatEta, writeEta, verifyEta],
      [
        acrobatEta > 0 ? Math.min(2, saveBand * 0.2) : 0,
        0,
        Math.min(2, saveBand * 0.15),
      ],
    );
    if (acrobatEta > 0) {
      sendEstimate(id, imagesEnd, acrobatEnd, acrobatEta, 'Fitting oversized pages for Acrobat');
    }
    callPython('pp_fit_acrobat_pages', id, `${outputPath}.acrobat-src.pdf`);
    sendEstimate(id, acrobatEnd, writeEnd, writeEta, 'Writing compressed PDF');
    callPython('pp_write_output', id, outputPath);
    sendEstimate(id, writeEnd, processingEnd, verifyEta, 'Verifying compressed PDF');
    const finalized = JSON.parse(callPython('pp_verify_output', id, outputPath));
    fatalRiskPhase = null;
    send('progress', {
      id,
      progress: processingEnd,
      message: opfsAvailable ? 'Saving result locally' : 'Preparing download',
    });
    if (finalized.warning) send('warning', { id, message: finalized.warning });
    if (Array.isArray(finalized.recoveredPages)) {
      for (const page of finalized.recoveredPages) {
        if (
          Number.isInteger(page) &&
          page >= 0 &&
          page < analyses.length &&
          analyses[page].usable
        ) {
          textSummary.nativePages = Math.max(0, textSummary.nativePages - 1);
          textSummary.rebuiltPages += 1;
        }
      }
    }
    await terminateOCR();
    callPython('pp_close', id);

    const usedOriginal =
      finalized.size >= file.size && textSummary.ocrPages === 0 &&
      !finalized.resizedPages?.length;
    if (usedOriginal) send('warning', { id, message: ORIGINAL_KEPT_WARNING });
    const resultTextSummary = usedOriginal
      ? {
          nativePages: analyses.filter((analysis) => analysis.usable).length,
          rebuiltPages: 0,
          ocrPages: 0,
          imageOnlyPages: analyses.filter((analysis) => !analysis.usable).length,
        }
      : textSummary;
    if (finalized.size >= file.size && textSummary.ocrPages > 0) {
      send('warning', {
        id,
        message: 'Searchable text was added, but the resulting PDF is larger than the source.',
      });
    }
    const metadata = {
      originalName: file.name,
      originalSize: file.size,
      settings,
      textSummary: resultTextSummary,
      usedOriginal,
      warning: usedOriginal ? ORIGINAL_KEPT_WARNING : finalized.warning || undefined,
    };
    await deliverPdfResult({
      jobId: id,
      sourcePath: usedOriginal ? mounted.inputPath : outputPath,
      outputName,
      metadata,
      pages,
      textSummary: resultTextSummary,
      usedOriginal,
      opfsAvailable,
      progressFrom: processingEnd,
    });
  } catch (error) {
    await terminateOCR();
    const fallback = recoveryForFatalError(error, fatalRiskPhase, fallbacks);
    runtimeTrapped = fatalRiskPhase !== null && isRuntimeBoundsTrap(error);
    send('job-error', {
      id,
      message: safeMessage(error),
      stack: error instanceof Error && error.stack ? error.stack : '',
      fallback,
    });
  } finally {
    // A WebAssembly bounds trap poisons the Pyodide instance. Do not call into
    // it again; the queue will replace this worker before applying the fallback.
    if (!runtimeTrapped) {
      await closeHelpersForJob(id);
      try {
        callPython('pp_close', id);
      } catch {
        /* ignore */
      }
      if (mounted) unmountInput(mounted.mountPath);
      if (outputPath) {
        try {
          pyodide.FS.unlink(outputPath);
        } catch {
          /* ignore */
        }
      }
    }
    if (staged) await removeStagedInput(id);
  }
}

async function removeStagedInput(jobId: string): Promise<void> {
  if (!navigator.storage || !navigator.storage.getDirectory) return;
  try {
    const root: any = await navigator.storage.getDirectory();
    const pixelpress = await root.getDirectoryHandle('pixelpress');
    const jobs = await pixelpress.getDirectoryHandle('jobs');
    const directory = await jobs.getDirectoryHandle(jobId);
    await directory.removeEntry('input.pdf');
  } catch {
    /* ignore */
  }
}

async function removeOPFSJob(id: string): Promise<void> {
  if (!navigator.storage || !navigator.storage.getDirectory) return;
  try {
    const root: any = await navigator.storage.getDirectory();
    const pixelpress = await root.getDirectoryHandle('pixelpress');
    const jobs = await pixelpress.getDirectoryHandle('jobs');
    await jobs.removeEntry(id, { recursive: true });
  } catch {
    /* ignore */
  }
}

self.onmessage = async (event: MessageEvent<WorkerInbound>) => {
  const data = event.data;
  if (!data) return;
  if (IS_HELPER) {
    if (data.type === 'init-helper') setupHelperPort(data.port);
    return;
  }
  if (data.type === 'attach-helper') {
    attachHelperPort(data.helperId, data.port);
    return;
  }
  if (data.type === 'helper-lost') {
    dropHelperClient(data.helperId, 'Helper worker lost');
    return;
  }
  if (data.type === 'process') await processJob(data);
  if (data.type === 'remove') await removeOPFSJob(data.id);
};

if (!IS_HELPER) {
  self.postMessage({ type: 'runtime', status: 'loading', message: 'Worker connected' });
}
void boot();
