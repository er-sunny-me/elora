export interface BrowserMicDevice {
  deviceId: string;
  label: string;
}

const WORKLET_SOURCE = `
class RoseMicProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._buf = new Float32Array(2048);
    this._offset = 0;
  }
  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0]) return true;
    const ch = input[0];
    let i = 0;
    while (i < ch.length) {
      const take = Math.min(ch.length - i, this._buf.length - this._offset);
      this._buf.set(ch.subarray(i, i + take), this._offset);
      this._offset += take;
      i += take;
      if (this._offset >= this._buf.length) {
        const copy = new Float32Array(this._buf);
        this.port.postMessage(copy.buffer, [copy.buffer]);
        this._offset = 0;
      }
    }
    return true;
  }
}
registerProcessor("rose-mic-processor", RoseMicProcessor);
`;

export function resampleFloatToInt16(
  input: Float32Array,
  srcRate: number,
  dstRate = 16000
): Int16Array {
  if (input.length === 0) return new Int16Array(0);
  if (srcRate === dstRate) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i++) {
      const s = Math.max(-1, Math.min(1, input[i]));
      out[i] = s < 0 ? s * 32768 : s * 32767;
    }
    return out;
  }
  const ratio = srcRate / dstRate;
  const outLen = Math.max(1, Math.floor(input.length / ratio));
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const idx = Math.floor(pos);
    const frac = pos - idx;
    const s0 = input[idx] ?? 0;
    const s1 = input[Math.min(idx + 1, input.length - 1)] ?? s0;
    const val = Math.max(-1, Math.min(1, s0 + (s1 - s0) * frac));
    out[i] = val < 0 ? val * 32768 : val * 32767;
  }
  return out;
}

export async function listBrowserMicrophones(): Promise<BrowserMicDevice[]> {
  if (!navigator.mediaDevices?.enumerateDevices) return [];
  const devices = await navigator.mediaDevices.enumerateDevices();
  return devices
    .filter((d) => d.kind === "audioinput")
    .map((d, idx) => ({
      deviceId: d.deviceId,
      label: d.label || `Browser Microphone ${idx + 1}`,
    }));
}

export class WebAudioEngine {
  private ctx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private workletNode: AudioWorkletNode | null = null;
  private scriptNode: ScriptProcessorNode | null = null;
  private workletLoaded = false;

  private activeSources = new Set<AudioBufferSourceNode>();
  private nextPlayTime = 0;
  private pending16k: number[] = [];
  private muted = false;
  private activeLabel = "";
  private speakerDecayTimer: number | null = null;
  private noiseGate = 0;

  private onMicPcm: ((buf: ArrayBuffer) => void) | null = null;
  private onMicAmp: ((amp: number) => void) | null = null;
  private onSpeakerAmp: ((amp: number) => void) | null = null;

  get isRunning(): boolean {
    return this.stream !== null;
  }

  get currentMicLabel(): string {
    return this.activeLabel;
  }

  setMuted(muted: boolean): void {
    this.muted = muted;
    if (muted) {
      this.onMicAmp?.(0);
    }
  }

  setNoiseGate(threshold: number): void {
    this.noiseGate = Math.max(0, Math.min(0.2, threshold));
  }

  async playWakeChime(): Promise<void> {
    try {
      const ctx = await this.ensureContext();
      const now = ctx.currentTime;
      for (const [freq, delay, dur] of [
        [660, 0, 0.14],
        [990, 0.09, 0.22],
      ] as const) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(freq, now + delay);
        gain.gain.setValueAtTime(0.0001, now + delay);
        gain.gain.exponentialRampToValueAtTime(0.14, now + delay + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + delay + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + delay);
        osc.stop(now + delay + dur + 0.02);
      }
    } catch {
      // ignore autoplay issues
    }
  }

  async ensureContext(): Promise<AudioContext> {
    if (!this.ctx || this.ctx.state === "closed") {
      this.ctx = new AudioContext();
      this.workletLoaded = false;
    }
    if (this.ctx.state === "suspended") {
      await this.ctx.resume();
    }
    return this.ctx;
  }

  async start(opts: {
    deviceId?: string;
    muted?: boolean;
    onMicPcm: (buf: ArrayBuffer) => void;
    onMicAmp: (amp: number) => void;
    onSpeakerAmp: (amp: number) => void;
  }): Promise<string> {
    this.onMicPcm = opts.onMicPcm;
    this.onMicAmp = opts.onMicAmp;
    this.onSpeakerAmp = opts.onSpeakerAmp;
    this.muted = Boolean(opts.muted);

    if (this.stream) {
      return this.activeLabel;
    }

    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error("Browser does not support microphone capture (getUserMedia).");
    }

    const ctx = await this.ensureContext();
    const audioConstraints: MediaTrackConstraints = {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
    };
    if (opts.deviceId && opts.deviceId !== "auto") {
      audioConstraints.deviceId = { ideal: opts.deviceId };
    }

    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: audioConstraints,
      video: false,
    });

    const track = this.stream.getAudioTracks()[0];
    this.activeLabel = track?.label || "Browser Microphone";
    this.pending16k = [];

    this.sourceNode = ctx.createMediaStreamSource(this.stream);

    if (ctx.audioWorklet) {
      if (!this.workletLoaded) {
        const blob = new Blob([WORKLET_SOURCE], { type: "application/javascript" });
        const url = URL.createObjectURL(blob);
        try {
          await ctx.audioWorklet.addModule(url);
          this.workletLoaded = true;
        } finally {
          URL.revokeObjectURL(url);
        }
      }
      const worklet = new AudioWorkletNode(ctx, "rose-mic-processor");
      worklet.port.onmessage = (evt: MessageEvent<ArrayBuffer>) => {
        this.handleMicFloatBuffer(new Float32Array(evt.data), ctx.sampleRate);
      };
      this.sourceNode.connect(worklet);
      // Connect through a zero-gain node so Chromium keeps the worklet ticking
      const silent = ctx.createGain();
      silent.gain.value = 0;
      worklet.connect(silent);
      silent.connect(ctx.destination);
      this.workletNode = worklet;
    } else {
      const proc = ctx.createScriptProcessor(2048, 1, 1);
      proc.onaudioprocess = (evt) => {
        this.handleMicFloatBuffer(evt.inputBuffer.getChannelData(0), ctx.sampleRate);
      };
      this.sourceNode.connect(proc);
      const silent = ctx.createGain();
      silent.gain.value = 0;
      proc.connect(silent);
      silent.connect(ctx.destination);
      this.scriptNode = proc;
    }

    return this.activeLabel;
  }

  private handleMicFloatBuffer(floatChunk: Float32Array, sampleRate: number): void {
    if (!this.stream) return;
    if (this.muted) {
      this.onMicAmp?.(0);
      return;
    }

    const int16 = resampleFloatToInt16(floatChunk, sampleRate, 16000);
    if (int16.length === 0) return;

    let sumSq = 0;
    for (let i = 0; i < int16.length; i++) {
      const n = int16[i] / 32768;
      sumSq += n * n;
    }
    const rms = Math.min(1, Math.sqrt(sumSq / int16.length) * 4.5);
    this.onMicAmp?.(rms);

    if (this.noiseGate > 0 && rms < this.noiseGate) {
      int16.fill(0);
    }

    for (let i = 0; i < int16.length; i++) {
      this.pending16k.push(int16[i]);
    }

    while (this.pending16k.length >= 960) {
      const packet = new Int16Array(this.pending16k.splice(0, 960));
      this.onMicPcm?.(packet.buffer);
    }
  }

  async playPcm24k(rawBuffer: ArrayBuffer): Promise<void> {
    if (rawBuffer.byteLength < 2) return;
    const ctx = await this.ensureContext();
    const int16 = new Int16Array(rawBuffer);
    const float32 = new Float32Array(int16.length);
    let sumSq = 0;
    for (let i = 0; i < int16.length; i++) {
      const f = int16[i] / 32768;
      float32[i] = f;
      sumSq += f * f;
    }
    const rms = Math.min(1, Math.sqrt(sumSq / int16.length) * 3.4);
    this.onSpeakerAmp?.(rms);

    const audioBuf = ctx.createBuffer(1, float32.length, 24000);
    audioBuf.copyToChannel(float32, 0);

    const src = ctx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(ctx.destination);

    const now = ctx.currentTime;
    if (this.nextPlayTime < now + 0.01) {
      this.nextPlayTime = now + 0.035;
    }
    const startAt = this.nextPlayTime;
    this.nextPlayTime += audioBuf.duration;

    this.activeSources.add(src);
    src.onended = () => {
      this.activeSources.delete(src);
      if (this.activeSources.size === 0) {
        if (this.speakerDecayTimer) window.clearTimeout(this.speakerDecayTimer);
        this.speakerDecayTimer = window.setTimeout(() => {
          if (this.activeSources.size === 0) {
            this.onSpeakerAmp?.(0);
          }
        }, 120);
      }
    };
    src.start(startAt);
  }

  flushPlayback(): void {
    for (const src of this.activeSources) {
      try {
        src.stop();
      } catch {
        // already stopped
      }
    }
    this.activeSources.clear();
    this.nextPlayTime = 0;
    this.onSpeakerAmp?.(0);
  }

  stop(): void {
    this.flushPlayback();
    this.pending16k = [];
    this.activeLabel = "";

    try {
      this.workletNode?.disconnect();
    } catch {
      // ignore
    }
    this.workletNode = null;

    try {
      this.scriptNode?.disconnect();
    } catch {
      // ignore
    }
    this.scriptNode = null;

    try {
      this.sourceNode?.disconnect();
    } catch {
      // ignore
    }
    this.sourceNode = null;

    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        track.stop();
      }
      this.stream = null;
    }
    this.onMicAmp?.(0);
  }

  async testMic(deviceId?: string): Promise<{ label: string; sampleRate: number; peakLevel: number }> {
    const ctx = await this.ensureContext();
    const audioConstraints: MediaTrackConstraints = {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
    };
    if (deviceId && deviceId !== "auto") {
      audioConstraints.deviceId = { ideal: deviceId };
    }
    const st = await navigator.mediaDevices.getUserMedia({ audio: audioConstraints, video: false });
    const track = st.getAudioTracks()[0];
    const label = track?.label || "Browser Microphone";
    const src = ctx.createMediaStreamSource(st);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    src.connect(analyser);

    const data = new Float32Array(analyser.fftSize);
    let peak = 0;
    const started = performance.now();
    while (performance.now() - started < 550) {
      analyser.getFloatTimeDomainData(data);
      let sumSq = 0;
      for (let i = 0; i < data.length; i++) {
        sumSq += data[i] * data[i];
      }
      const rms = Math.min(1, Math.sqrt(sumSq / data.length) * 4.5);
      if (rms > peak) peak = rms;
      await new Promise((r) => window.setTimeout(r, 40));
    }

    src.disconnect();
    st.getTracks().forEach((t) => t.stop());
    return { label, sampleRate: ctx.sampleRate, peakLevel: Number(peak.toFixed(3)) };
  }
}
