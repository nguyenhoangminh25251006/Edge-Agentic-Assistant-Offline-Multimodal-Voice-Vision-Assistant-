import { useCallback, useEffect, useRef, useState } from "react";

const AUDIO_EVENT_NAME = "hmi:piper-audio";
const MAX_METADATA_BYTES = 1024;
const MAX_PENDING_CLIPS = 8;

interface PiperAudioClip {
  sampleRate: number;
  preempt: boolean;
  pcm: ArrayBuffer;
}

function decodeFrame(frame: ArrayBuffer): PiperAudioClip {
  if (frame.byteLength < 6) throw new Error("Piper audio frame is too short");
  const metadataLength = new DataView(frame).getUint32(0, false);
  if (metadataLength === 0 || metadataLength > MAX_METADATA_BYTES || frame.byteLength <= 4 + metadataLength) {
    throw new Error("Piper audio frame has invalid metadata length");
  }

  const metadata = JSON.parse(
    new TextDecoder().decode(frame.slice(4, 4 + metadataLength)),
  ) as { request_id?: unknown; sample_rate?: unknown; preempt?: unknown };
  const pcm = frame.slice(4 + metadataLength);
  if (
    typeof metadata.request_id !== "string" ||
    !metadata.request_id ||
    typeof metadata.sample_rate !== "number" ||
    !Number.isInteger(metadata.sample_rate) ||
    metadata.sample_rate < 8000 ||
    metadata.sample_rate > 48000 ||
    typeof metadata.preempt !== "boolean" ||
    pcm.byteLength === 0 ||
    pcm.byteLength % 2 !== 0
  ) {
    throw new Error("Piper audio frame contains invalid fields");
  }
  return { sampleRate: metadata.sample_rate, preempt: metadata.preempt, pcm };
}

export function useBrowserPiperAudio(): {
  playing: boolean;
  enableAudio: () => void;
} {
  const [playing, setPlaying] = useState(false);
  const contextRef = useRef<AudioContext | null>(null);
  const sourcesRef = useRef(new Set<AudioBufferSourceNode>());
  const pendingRef = useRef<PiperAudioClip[]>([]);
  const nextStartAtRef = useRef(0);
  const drainRef = useRef<() => void>(() => {});

  useEffect(() => {
    const drain = () => {
      const context = contextRef.current;
      if (!context || context.state !== "running") return;

      while (pendingRef.current.length > 0) {
        const clip = pendingRef.current.shift();
        if (!clip) continue;

        const samples = new Int16Array(clip.pcm);
        const buffer = context.createBuffer(1, samples.length, clip.sampleRate);
        const channel = buffer.getChannelData(0);
        for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 32768;

        const source = context.createBufferSource();
        source.buffer = buffer;
        source.connect(context.destination);
        source.onended = () => {
          sourcesRef.current.delete(source);
          if (sourcesRef.current.size === 0 && pendingRef.current.length === 0) {
            nextStartAtRef.current = context.currentTime;
            setPlaying(false);
          }
        };
        const startAt = Math.max(context.currentTime, nextStartAtRef.current);
        sourcesRef.current.add(source);
        setPlaying(true);
        source.start(startAt);
        nextStartAtRef.current = startAt + buffer.duration;
      }
    };
    drainRef.current = drain;

    const onAudio = (event: Event) => {
      let clip: PiperAudioClip;
      try {
        clip = decodeFrame((event as CustomEvent<ArrayBuffer>).detail);
      } catch (error) {
        console.error("Could not decode Piper audio from the HMI", error);
        return;
      }

      const context = contextRef.current ?? new AudioContext();
      contextRef.current = context;
      if (clip.preempt) {
        pendingRef.current = [];
        for (const source of sourcesRef.current) {
          source.onended = null;
          source.stop();
        }
        sourcesRef.current.clear();
        nextStartAtRef.current = context.currentTime;
        setPlaying(false);
      }
      if (pendingRef.current.length >= MAX_PENDING_CLIPS) {
        console.error("Browser Piper audio queue is full; dropping the newest clip");
        return;
      }
      pendingRef.current.push(clip);
      if (context.state === "running") {
        drainRef.current();
      } else {
        void context.resume().then(() => drainRef.current()).catch((error: unknown) => {
          console.error("Browser audio is blocked; click Enable Piper audio to allow playback", error);
        });
      }
    };

    window.addEventListener(AUDIO_EVENT_NAME, onAudio);
    return () => {
      window.removeEventListener(AUDIO_EVENT_NAME, onAudio);
      for (const source of sourcesRef.current) {
        source.onended = null;
        source.stop();
      }
      sourcesRef.current.clear();
      pendingRef.current = [];
      void contextRef.current?.close();
      contextRef.current = null;
    };
  }, []);

  const enableAudio = useCallback(() => {
    const context = contextRef.current ?? new AudioContext();
    contextRef.current = context;
    void context.resume().then(() => drainRef.current()).catch((error: unknown) => {
      console.error("Could not enable browser Piper audio", error);
    });
  }, []);

  return { playing, enableAudio };
}
