/**
 * Uploads MediaRecorder chunks while the interview is still being recorded, then
 * finalizes the video once the server has acknowledged every one of them.
 *
 * Chunks are never sent with `total_chunks`, so the server does not merge on its
 * own: the merge is requested by finalize_upload, after everything has arrived.
 */

export interface UploadTarget {
  interviewId: string;
  sessionId: string;
}

export interface ChunkUploaderOptions {
  baseUrl: string;
  /** null while the ids are unknown; chunks are queued until then. */
  getTarget: () => UploadTarget | null;
  /** Read before every request, so a refreshed auth token is picked up. */
  getAuthHeaders: () => Record<string, string>;
  concurrency?: number;
  maxAttempts?: number;
  fetch?: typeof fetch;
  setTimeout?: (fn: () => void, ms: number) => unknown;
  clearTimeout?: (id: any) => void;
  random?: () => number;
}

interface Chunk {
  blob: Blob | null; // released once the server has it
  state: 'queued' | 'uploading' | 'done' | 'failed';
  retryable: boolean;
  error: string;
}

interface Reply {
  status: number; // 0 = network error or timeout
  data: any;
}

const CHUNK_TIMEOUT_MS = 300_000; // generous: a slow uplink shares it between 3 chunks
const RESET_TIMEOUT_MS = 30_000;
const FINALIZE_TIMEOUT_MS = 300_000; // the merge runs inside this request
const MAX_DELAY_MS = 15_000;
const MAX_FINALIZING_POLLS = 60;

const isOk = (status: number) => status >= 200 && status < 300;
const isRetryable = (status: number) => status === 0 || status === 408 || status === 429 || status >= 500;
const describe = (reply: Reply) => reply.data?.error || (reply.status ? `HTTP ${reply.status}` : 'network error');

export class ChunkUploader {
  private options: ChunkUploaderOptions;
  private chunks: Chunk[] = [];
  private target: UploadTarget | null = null;
  private resetState: 'none' | 'running' | 'done' = 'none';
  private inFlight = 0;
  private disposed = false;
  private drainWaiters: (() => void)[] = [];
  private controllers = new Set<AbortController>();
  private finishing: Promise<any> | null = null;
  private result: any = null;

  constructor(options: ChunkUploaderOptions) {
    this.options = options;
  }

  /** True while leaving the page would lose part of the recording. */
  get hasUnsaved() {
    return !this.disposed && !this.result && this.chunks.length > 0;
  }

  /** Bytes of recording currently held in memory. */
  get retainedBytes() {
    return this.chunks.reduce((sum, c) => sum + (c.blob?.size ?? 0), 0);
  }

  add(blob: Blob) {
    if (this.disposed || blob.size === 0) return;
    // A new chunk is a good moment to try again the ones an outage left behind.
    this.requeue(c => c.retryable);
    this.chunks.push({ blob, state: 'queued', retryable: true, error: '' });
    this.pump();
  }

  /**
   * Uploads what is left and finalizes. Rejects if anything could not be saved;
   * calling it again retries, with the failed chunks still in memory.
   */
  finish(finalizeFields: Record<string, string>): Promise<any> {
    if (this.result) return Promise.resolve(this.result);
    if (!this.finishing) {
      this.finishing = this.runFinish(finalizeFields).finally(() => {
        this.finishing = null;
      });
    }
    return this.finishing;
  }

  dispose() {
    this.disposed = true;
    this.controllers.forEach(c => c.abort());
    this.chunks = [];
    this.wakeDrainWaiters();
  }

  private async runFinish(finalizeFields: Record<string, string>) {
    if (this.chunks.length === 0) throw new Error('No recording data was captured');
    this.requeue(() => true);
    await this.drain();

    const failed = this.chunks.filter(c => c.state !== 'done');
    if (this.disposed) throw new Error('Upload cancelled');
    if (!this.target) throw new Error('Missing interview_id or session_id');
    if (failed.length > 0) {
      const reason = this.chunks.find(c => c.state === 'failed')?.error;
      throw new Error(`${failed.length} of ${this.chunks.length} recording parts could not be uploaded (${reason})`);
    }

    this.result = await this.finalize({
      ...finalizeFields,
      session_id: this.target.sessionId,
      interview_id: this.target.interviewId,
      total_chunks: this.chunks.length,
    });
    return this.result;
  }

  private async finalize(body: object): Promise<any> {
    const maxAttempts = this.options.maxAttempts ?? 6;
    let failures = 0;
    let polls = 0;
    for (;;) {
      const reply = await this.postJson('/media/finalize_upload', body, FINALIZE_TIMEOUT_MS);
      if (this.disposed) throw new Error('Upload cancelled');
      const { status, data } = reply;

      if (status === 202) {
        // Another request is still merging.
        if (++polls > MAX_FINALIZING_POLLS) throw new Error('The server is still processing the video');
        await this.backoff(polls);
      } else if (isOk(status) && data?.status === 'done') {
        return data;
      } else if (isOk(status) && data?.status === 'completed') {
        // This call did the merge. Asking again returns 'done' with the file path.
        if (data.file) return data;
        const again = await this.postJson('/media/finalize_upload', body, FINALIZE_TIMEOUT_MS);
        return isOk(again.status) && again.data?.status === 'done' ? again.data : data;
      } else if (status === 409 && data?.missing) {
        // Every part was acknowledged and released, so none can be sent again.
        throw new Error(`The server is missing ${data.missing.length} recording part(s)`);
      } else if (isRetryable(status) && ++failures < maxAttempts) {
        await this.backoff(failures);
      } else {
        throw new Error(describe(reply));
      }
    }
  }

  private requeue(which: (c: Chunk) => boolean) {
    for (const chunk of this.chunks) {
      if (chunk.state === 'failed' && which(chunk)) chunk.state = 'queued';
    }
  }

  private drain() {
    return new Promise<void>(resolve => {
      this.drainWaiters.push(resolve);
      this.pump();
    });
  }

  private wakeDrainWaiters() {
    this.drainWaiters.splice(0).forEach(resolve => resolve());
  }

  private pump() {
    if (this.disposed) return;
    this.target = this.target ?? this.options.getTarget();
    if (this.target && this.chunks.length > 0) {
      if (this.resetState === 'none') this.reset(this.target);
      if (this.resetState !== 'done') return;

      const limit = this.options.concurrency ?? 3;
      // The server creates its upload record on the first chunk, so that one goes alone.
      const candidates = this.chunks[0].state === 'done' ? this.chunks : this.chunks.slice(0, 1);
      for (let index = 0; index < candidates.length && this.inFlight < limit; index++) {
        if (candidates[index].state === 'queued') this.upload(candidates[index], index, this.target);
      }
    }
    if (this.inFlight === 0) this.wakeDrainWaiters();
  }

  // Clears chunks left on the server by an earlier attempt at this session (e.g. a page reload).
  private async reset(target: UploadTarget) {
    this.resetState = 'running';
    await this.postJson(
      '/media/reset_chunks',
      { interview_id: target.interviewId, session_id: target.sessionId },
      RESET_TIMEOUT_MS
    );
    this.resetState = 'done';
    this.pump();
  }

  private async upload(chunk: Chunk, index: number, target: UploadTarget) {
    chunk.state = 'uploading';
    this.inFlight++;
    const maxAttempts = this.options.maxAttempts ?? 6;
    for (let attempt = 1; !this.disposed; attempt++) {
      const form = new FormData();
      form.append('file', new Blob([chunk.blob!], { type: 'video/webm' }), `chunk_${String(index).padStart(4, '0')}.webm`);
      form.append('interview_id', target.interviewId);
      form.append('session_id', target.sessionId);
      form.append('chunk_index', String(index));

      const reply = await this.post('/media/upload_chunk', form, {}, CHUNK_TIMEOUT_MS);
      if (isOk(reply.status)) {
        chunk.state = 'done';
        chunk.blob = null;
        break;
      }
      chunk.retryable = isRetryable(reply.status);
      chunk.error = describe(reply);
      if (!chunk.retryable || attempt >= maxAttempts) {
        chunk.state = 'failed';
        console.error(`Failed to upload chunk ${index}: ${chunk.error}`);
        break;
      }
      await this.backoff(attempt);
    }
    this.inFlight--;
    this.pump();
  }

  private backoff(attempt: number) {
    const ceiling = Math.min(MAX_DELAY_MS, 1000 * 2 ** (attempt - 1));
    const delay = ceiling / 2 + (this.options.random ?? Math.random)() * (ceiling / 2);
    return new Promise<void>(resolve => {
      (this.options.setTimeout ?? ((fn, ms) => setTimeout(fn, ms)))(resolve, delay);
    });
  }

  private postJson(path: string, body: object, timeoutMs: number) {
    return this.post(path, JSON.stringify(body), { 'Content-Type': 'application/json' }, timeoutMs);
  }

  private async post(path: string, body: BodyInit, headers: Record<string, string>, timeoutMs: number): Promise<Reply> {
    const controller = new AbortController();
    this.controllers.add(controller);
    const setTimer = this.options.setTimeout ?? ((fn, ms) => setTimeout(fn, ms));
    const clearTimer = this.options.clearTimeout ?? (id => clearTimeout(id));
    const timer = setTimer(() => controller.abort(), timeoutMs);
    try {
      const response = await (this.options.fetch ?? fetch)(`${this.options.baseUrl}${path}`, {
        method: 'POST',
        headers: { ...this.options.getAuthHeaders(), ...headers },
        body,
        signal: controller.signal,
      });
      const data = await response.json().catch(() => null);
      return { status: response.status, data };
    } catch {
      return { status: 0, data: null };
    } finally {
      clearTimer(timer);
      this.controllers.delete(controller);
    }
  }
}
