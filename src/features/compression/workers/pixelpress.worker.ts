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
import { splitBand } from '../utils/progress-estimate';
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

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

/**
 * The fixed boundaries of the bar. Everything up to `pagesStart` costs roughly
 * the same whatever the job is doing, so those bands are constants; the split
 * of `pagesStart`-`processingEnd` between the per-page pass and finalisation
 * depends entirely on the strategy and is worked out per job by `splitBand`.
 */
const PROGRESS = {
  stageStart: 1,
  stageEnd: 4,
  analysisStart: 4,
  analysisEnd: 8,
  /** Where the per-page pass begins. Where it ends depends on the job. */
  pagesStart: 8,
  /** Where processing ends and the result is written out. */
  processingEnd: 96,
  outputStart: 96,
  outputEnd: 99,
} as const;

/**
 * The single scale for the per-page pass. Every page owns an equal slice of the
 * pages band whichever branch (OCR, flatten, preserve) handles it, and
 * `fraction` is how far through that page we are, so the bar never rewinds when
 * the branch changes from one page to the next. `end` is where the band stops,
 * which the job works out from its own mix of pages.
 */
function pageProgress(page: number, pages: number, fraction: number, end: number): number {
  return round1(
    PROGRESS.pagesStart + ((page + fraction) / Math.max(pages, 1)) * (end - PROGRESS.pagesStart),
  );
}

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
  from: number = PROGRESS.outputStart,
): Promise<{ size: number; opfsPath: string }> {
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
  progressFrom = PROGRESS.outputStart,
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
  language: ResolvedSettings['ocrLanguage'],
  desiredCount: number,
): Promise<any[]> {
  if (!createOCRWorker) {
    const languageLabel = OCR_LANGUAGE_LABELS[language];
    send('progress', {
      id: jobId,
      progress: progressAt,
      message: `Loading the ${languageLabel} text recognition model for the first time`,
    });
    const tesseractModule: any = await import(/* @vite-ignore */ TESSERACT_URL);
    const tesseractAPI = tesseractModule.default || tesseractModule;
    createOCRWorker = tesseractAPI.createWorker || tesseractModule.createWorker;
    if (typeof createOCRWorker !== 'function') {
      throw new Error('The text recognition module loaded without a createWorker API.');
    }
  }
  const makeWorker = (slot: number) =>
    createOCRWorker!(language, 1, {
      logger(message: any) {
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
      mounted = mountInput(id, readableFile);
      send('progress', { id, progress: PROGRESS.stageEnd, message: 'Inspecting PDF' });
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
      mounted = mountInput(id, readableFile);
      opened = JSON.parse(callPython('pp_open', id, mounted.inputPath, settingsJson));
    }
    const pages: number = opened.pages;
    if (!pages) throw new Error('This PDF has no pages.');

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

    const analyses: PageAnalysis[] = [];
    for (let page = 0; page < pages; page += 1) {
      send('progress', {
        id,
        progress:
          PROGRESS.analysisStart +
          Math.round(((page + 1) / pages) * (PROGRESS.analysisEnd - PROGRESS.analysisStart)),
        message: `Checking searchable text · page ${page + 1} of ${pages}`,
      });
      const analysis = JSON.parse(
        callPython('pp_analyze_page', id, page, settings.strategy === 'auto'),
      ) as PageAnalysis;
      analyses.push(analysis);
    }

    const flattenPlanJsons = new Map<number, string>();
    const pageDecisions = analyses.map((analysis, page) => {
      const decision = explainPageStrategy(settings.strategy, analysis);
      if (settings.strategy !== 'auto' || decision.strategy !== 'flatten') return decision;
      const planJson = String(callPython('pp_plan_flatten_page', id, page, true));
      const plan = JSON.parse(planJson);
      if (plan.tiles === 1) {
        flattenPlanJsons.set(page, planJson);
        return decision;
      }
      return {
        ...decision,
        strategy: 'optimize' as const,
        reason: `Preserved native detail because flattening at ${Math.round(plan.dpi)} DPI would require ${plan.tiles} regions (${plan.width} × ${plan.height} pixels).`,
      };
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
    // can be sized against each other. The two strategies sit at opposite ends:
    // flattening spends everything rasterising pages and reaches no image pass,
    // while preserving copies pages in milliseconds (or skips copying when all
    // pages stay native) and does its real work on the embedded images afterwards.
    const pagesEta = pageStrategies.reduce(
      (total, strategy, page) =>
        total +
        (strategy === 'flatten' ? ETA.flattenPage : allNative ? 0 : ETA.preservePage) +
        (needsOcr[page] ? ETA.ocrPage : 0),
      0,
    );
    // Only preserved pages reach the image passes; the rest is writing the file.
    const finalizeEta =
      ETA.saveBase +
      (nativePages.length > 0
        ? ETA.nativeBase + ETA.imagePerImage * nativePages.length
        : 0);
    const [pagesEnd] = splitBand(PROGRESS.pagesStart, PROGRESS.processingEnd, [
      pagesEta,
      finalizeEta,
    ]);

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
          send('progress', {
            id,
            progress: round1(
              PROGRESS.pagesStart +
                (flattenedCompleted / flattenPages.length) * (buildEnd - PROGRESS.pagesStart),
            ),
            message: `Flattening · ${flattenedCompleted} of ${flattenPages.length} vector pages`,
          });
        },
      });
      flushReadyPages();
    } else {
      for (let page = 0; page < pages; page += 1) {
        const analysis = analyses[page];
        const flattened = pageStrategies[page] === 'flatten';
        if (flattened) {
          // A single huge page can be dozens of tiles, so the bar advances per
          // tile rather than per page — otherwise it sits still for minutes.
          const label = `Flattening · page ${page + 1} of ${pages}`;
          send('progress', {
            id,
            progress: pageProgress(page, pages, 0, buildEnd),
            message: label,
          });
          const flatten = JSON.parse(callPython('pp_begin_flatten_page', id, page));
          for (let tile = 0; tile < flatten.tiles; tile += 1) {
            callPython('pp_flatten_tile', id, tile);
            send('progress', {
              id,
              progress: pageProgress(page, pages, (tile + 1) / flatten.tiles, buildEnd),
              message:
                `${label} · ${Math.round(flatten.dpi)} DPI` +
                (flatten.tiles > 1 ? ` · region ${tile + 1} of ${flatten.tiles}` : ''),
            });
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
              progress: pageProgress(page, pages, 1, buildEnd),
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
      const recognizers = await getOCRWorkers(
        id,
        buildEnd,
        settings.ocrLanguage,
        ocrConcurrency,
      );
      const totalTiles = Math.max(tileTasks.length, 1);
      ocrPoolProgress = {
        jobId: id,
        from: buildEnd,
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
                buildEnd + (ocrPoolProgress.completedTiles / totalTiles) * (pagesEnd - buildEnd),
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
    // Three of the four stages below disappear into one blocking PyMuPDF call,
    // so the UI thread animates their bands from an estimate instead. Each
    // estimate is superseded the moment a real progress message arrives.
    const estimate = (from: number, to: number, etaMs: number, message: string): void =>
      send('progress-estimate', { id, from, to, etaMs: Math.round(etaMs), message });
    // The scan runs before its own cost can be measured, so it takes a small
    // fixed cut and the stages it sizes divide up what is left.
    const scanEnd = round1(pagesEnd + (PROGRESS.processingEnd - pagesEnd) * FINALIZE_SCAN_SHARE);
    estimate(
      pagesEnd,
      scanEnd,
      ETA.nativeBase + ETA.preservePage * pages,
      'Preparing pages for optimisation',
    );
    // Only preserved pages carry embedded images worth reworking; a fully
    // flattened document has already been re-encoded page by page. OCR is text-only.
    const imageDpi =
      nativePages.length > 0 && !fallbacks.includes('skip-image-optimization')
        ? IMAGE_DETAIL_TARGETS[settings.imageDetail]
        : null;
    fatalRiskPhase = imageDpi ? 'image-optimization' : null;
    const plan = JSON.parse(callPython('pp_begin_finalize', id, imageDpi));
    // Every supported raster is rewritten individually; only saving is opaque.
    const plannedImages = Number(plan.images) || 0;
    const imagesEta = plannedImages * ETA.imagePerImage;
    const saveEta = ETA.saveBase;
    const [imagesEnd] = splitBand(scanEnd, PROGRESS.processingEnd, [imagesEta, saveEta]);
    send('progress', {
      id,
      progress: scanEnd,
      message:
        plannedImages > 0
          ? `Optimising ${plannedImages} embedded ${plannedImages === 1 ? 'image' : 'images'}`
          : optimiseLabel,
    });
    const imageGroups =
      plannedImages >= 6
        ? (JSON.parse(callPython('pp_prepare_parallel_images', id)) as ParallelImageGroup[])
        : null;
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
      let completedImages = 0;
      let imageAborted = false;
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
          completedImages += 1 + group.duplicateXrefs.length;
          send('progress', {
            id,
            progress: round1(
              scanEnd + (Math.min(completedImages, plannedImages) / plannedImages) * (imagesEnd - scanEnd),
            ),
            message: `Recompressing · image ${Math.min(completedImages, plannedImages)} of ${plannedImages}`,
          });
        },
      });
    } else {
      for (let image = 0; image < plannedImages; image += 1) {
        send('progress', {
          id,
          progress: round1(scanEnd + (image / plannedImages) * (imagesEnd - scanEnd)),
          message: `Recompressing · image ${image + 1} of ${plannedImages}`,
        });
        // A failure discards the rest of the plan, so stepping further would
        // report images that are no longer going to be touched.
        if (JSON.parse(callPython('pp_optimize_image', id, image)).stopped) break;
      }
    }
    estimate(imagesEnd, PROGRESS.processingEnd, saveEta, 'Writing compressed PDF');
    const finalized = JSON.parse(callPython('pp_save_output', id, outputPath));
    fatalRiskPhase = null;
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
