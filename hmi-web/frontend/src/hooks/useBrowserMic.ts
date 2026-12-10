import { useEffect, useRef } from "react";

const TARGET_SAMPLE_RATE = 16000;

function downsampleToInt16(input: Float32Array, inputRate: number): ArrayBuffer {
  if (inputRate === TARGET_SAMPLE_RATE) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i++) {
      const s = Math.max(-1, Math.min(1, input[i]));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    return out.buffer;
  }
  const ratio = inputRate / TARGET_SAMPLE_RATE;
  const outLen = Math.max(1, Math.floor(input.length / ratio));
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const idx = Math.min(input.length - 1, Math.floor(i * ratio));
    const s = Math.max(-1, Math.min(1, input[idx]));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out.buffer;
}

export function useBrowserMic(active: boolean, suppressUpload = false): void {
  const suppressUploadRef = useRef(suppressUpload);

  useEffect(() => {
    suppressUploadRef.current = suppressUpload;
  }, [suppressUpload]);

  useEffect(() => {
    if (!active) return;

    let cancelled = false;
    let ws: WebSocket | null = null;
    let ctx: AudioContext | null = null;
    let stream: MediaStream | null = null;
    let processor: ScriptProcessorNode | null = null;
    let source: MediaStreamAudioSourceNode | null = null;

    const start = async () => {
      if (!navigator.mediaDevices?.getUserMedia) return;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (cancelled) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        ws = new WebSocket(`${proto}//${window.location.host}/ws/audio`);
        ws.binaryType = "arraybuffer";

        ctx = new AudioContext();
        source = ctx.createMediaStreamSource(stream);
        processor = ctx.createScriptProcessor(4096, 1, 1);
        const inputRate = ctx.sampleRate;

        processor.onaudioprocess = (ev) => {
          if (
            cancelled ||
            !ws ||
            ws.readyState !== WebSocket.OPEN ||
            suppressUploadRef.current
          ) {
            return;
          }
          const samples = ev.inputBuffer.getChannelData(0);
          ws.send(downsampleToInt16(samples, inputRate));
        };

        source.connect(processor);
        processor.connect(ctx.destination);
      } catch {
        // Mic permission denied or unavailable
      }
    };

    void start();

    return () => {
      cancelled = true;
      processor?.disconnect();
      source?.disconnect();
      void ctx?.close();
      stream?.getTracks().forEach((t) => t.stop());
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        ws.close();
      }
    };
  }, [active]);
}
