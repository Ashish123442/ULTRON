import { create } from 'zustand';
import { synthesizeSpeech, fetchTtsHealth } from './api';
import { toSpeakableText } from './message-text';

export type TtsState = 'idle' | 'loading' | 'speaking';

/**
 * Voice output is a single shared resource: one utterance at a time, for the
 * whole app. The state lives in one store rather than per component, because a
 * per-component hook would give every message its own audio element -- two
 * replies would then talk over each other, and autoplay would make that the
 * normal case rather than the exception.
 */
interface TtsStore {
  state: TtsState;
  /** id of the message currently loading or speaking, if any. */
  speakingId: string | null;
  error: string | null;
  /** Message whose read-aloud attempt failed, if any. */
  errorId: string | null;
  /** null until the health probe has answered. */
  available: boolean | null;
  /** Last message spoken by autoplay, so a re-render never repeats it. */
  autoSpokenId: string | null;
  speak: (id: string, text: string) => Promise<void>;
  stop: () => void;
  ensureHealth: () => Promise<void>;
  markAutoSpoken: (id: string) => void;
}

// Playback handles are not render state -- keeping them out of the store avoids
// re-rendering every subscriber when an audio element is swapped.
let audio: HTMLAudioElement | null = null;
let objectUrl: string | null = null;
let controller: AbortController | null = null;
let token = 0;
let healthProbe: Promise<void> | null = null;

/** Only a stream ending in the active conversation may trigger autoplay. */
export function shouldAutoplayFinishedReply(
  previousStreamingConversationId: string | null,
  activeId: string | null,
  streamIsActive: boolean,
  lastMessage: { id: string; role: string } | undefined,
  autoSpokenId: string | null,
): boolean {
  return previousStreamingConversationId !== null
    && previousStreamingConversationId === activeId
    && !streamIsActive
    && lastMessage !== undefined
    && lastMessage.role === 'assistant'
    && lastMessage.id !== autoSpokenId;
}

function teardown(): void {
  if (audio) {
    // Detach first: clearing src re-runs the media load algorithm, which fails
    // on an empty source and dispatches an `error` event. With the handler
    // still attached that surfaces as a bogus "Playback failed" after every
    // successful utterance.
    audio.onended = null;
    audio.onerror = null;
    audio.pause();
    audio.src = '';
    audio = null;
  }
  if (objectUrl) {
    URL.revokeObjectURL(objectUrl);
    objectUrl = null;
  }
  if (controller) {
    controller.abort();
    controller = null;
  }
}

// ULTRON: split a reply into pieces so speech can start after the first sentence.
export function splitForSpeech(text: string): string[] {
  const clean = text.trim();
  if (clean.length <= 120) return [clean];
  // Even pieces: while one piece plays the next is made, and an engine slightly slower than
  // real time only leaves a gap about as long as the difference in size between neighbours.
  const MAX_PIECE = 110;
  const FIRST_PIECE = 85;
  const sentences = clean.split(/(?<=[.!?])\s+/).filter((s) => s.length > 0);
  const parts: string[] = [];
  for (const s of sentences) {
    if (s.length <= MAX_PIECE + 20) {
      parts.push(s);
      continue;
    }
    // a long sentence: cut it at commas, semicolons or colons
    let cur = '';
    for (const bit of s.split(/(?<=[,;:])\s+/)) {
      if (cur && cur.length + bit.length + 1 > MAX_PIECE) {
        parts.push(cur);
        cur = bit;
      } else {
        cur = cur ? cur + ' ' + bit : bit;
      }
    }
    if (cur) parts.push(cur);
  }
  const out: string[] = [];
  let current = '';
  for (const p of parts) {
    const limit = out.length === 0 ? FIRST_PIECE : MAX_PIECE;
    if (current && current.length + p.length + 1 > limit) {
      out.push(current);
      current = p;
    } else {
      current = current ? current + ' ' + p : p;
    }
  }
  if (current) out.push(current);
  return out;
}

export const useTtsStore = create<TtsStore>((set, get) => ({
  state: 'idle',
  speakingId: null,
  error: null,
  errorId: null,
  available: null,
  autoSpokenId: null,

  ensureHealth: () => {
    if (healthProbe) return healthProbe;
    healthProbe = fetchTtsHealth()
      .then((health) => {
        set({ available: health.available });
        if (!health.available) healthProbe = null;
      })
      .catch(() => {
        set({ available: false });
        healthProbe = null;
      });
    return healthProbe;
  },

  markAutoSpoken: (id: string) => set({ autoSpokenId: id }),

  speak: async (id: string, text: string) => {
    const trimmed = toSpeakableText(text);
    if (!trimmed) return;

    // Bump before teardown so a synthesis still in flight is both aborted and
    // fenced off by the token, even if the abort loses the race.
    token += 1;
    const mine = token;
    teardown();
    set({ state: 'loading', speakingId: id, error: null, errorId: null });

    const ac = new AbortController();
    controller = ac;

    const handleErr = (err: unknown) => {
      if (mine !== token) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      teardown();
      set({
        state: 'idle',
        speakingId: null,
        error: err instanceof Error ? err.message : 'Speech synthesis failed',
        errorId: id,
      });
    };

    try {
      // ULTRON: speak piece by piece. While piece N plays, piece N+1 is already being made.
      const chunks = splitForSpeech(trimmed);
      let pending: Promise<Blob> = synthesizeSpeech(chunks[0], { signal: ac.signal });
      const playChunk = async (i: number): Promise<void> => {
        const blob = await pending;
        if (mine !== token) return;
        if (i + 1 < chunks.length) {
          pending = synthesizeSpeech(chunks[i + 1], { signal: ac.signal });
          pending.catch(() => {});
        }
        const url = URL.createObjectURL(blob);
        if (objectUrl) URL.revokeObjectURL(objectUrl);
        objectUrl = url;
        const el = new Audio(url);
        audio = el;

        el.onended = () => {
          if (mine !== token) return;
          if (i + 1 < chunks.length) {
            playChunk(i + 1).catch(handleErr);
          } else {
            teardown();
            set({ state: 'idle', speakingId: null });
          }
        };
        el.onerror = () => {
          if (mine !== token) return;
          teardown();
          set({ state: 'idle', speakingId: null, error: 'Playback failed', errorId: id });
        };

        await el.play();
        if (mine === token) set({ state: 'speaking', speakingId: id });
      };
      await playChunk(0);
    } catch (err) {
      handleErr(err);
    }
  },

  stop: () => {
    token += 1;
    teardown();
    set({ state: 'idle', speakingId: null, error: null, errorId: null });
  },
}));

/** Test seam: reset module-level playback handles between cases. */
export function __resetTtsForTests(): void {
  teardown();
  token = 0;
  healthProbe = null;
  useTtsStore.setState({
    state: 'idle',
    speakingId: null,
    error: null,
    errorId: null,
    available: null,
    autoSpokenId: null,
  });
}
