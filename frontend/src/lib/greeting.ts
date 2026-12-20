import { useTtsStore } from './tts';
import { useAppStore } from './store';
import { apiFetch } from './api';

const GREETING_ID = 'ultron-greeting';
const DONE_KEY = 'ultron-greeted';
const BRIEFED_KEY = 'ultron-briefed-date';

/** First start of the day: ask the backend for the spoken briefing (empty if none or already given). */
async function fetchBriefing(): Promise<string> {
  if (localStorage.getItem(BRIEFED_KEY) === new Date().toDateString()) return '';
  const ac = new AbortController();
  const timer = window.setTimeout(() => ac.abort(), 15000);
  try {
    const res = await apiFetch('/v1/speech/briefing', { signal: ac.signal });
    if (!res.ok) return '';
    const body = await res.json();
    return typeof body.text === 'string' ? body.text.trim() : '';
  } catch {
    return '';
  } finally {
    window.clearTimeout(timer);
  }
}

export function greetingFor(hour: number): string {
  if (hour < 12) return 'Good morning';
  if (hour < 18) return 'Good afternoon';
  return 'Good evening';
}

/** Speak once per window, unless the user clicks or types first. */
export function startGreeting(delayMs = 5000): () => void {
  if (sessionStorage.getItem(DONE_KEY)) return () => {};
  let cancelled = false;
  let timer = 0;
  let tries = 0;

  const detach = () => {
    window.removeEventListener('pointerdown', cancel, true);
    window.removeEventListener('keydown', cancel, true);
  };
  const cancel = () => {
    cancelled = true;
    window.clearTimeout(timer);
    detach();
  };

  const attempt = async () => {
    if (!useAppStore.getState().settings.voiceOutputEnabled) return detach();
    await useTtsStore.getState().ensureHealth();
    if (cancelled) return;
    if (!useTtsStore.getState().available) {
      // The voice may still be loading: try again for about 5 minutes.
      tries += 1;
      if (tries < 30) timer = window.setTimeout(attempt, 10000);
      else detach();
      return;
    }
    sessionStorage.setItem(DONE_KEY, '1');
    const briefing = await fetchBriefing();
    if (cancelled) return;
    const text = `${greetingFor(new Date().getHours())}, Mr. Singh.` + (briefing ? ` ${briefing}` : '');
    await useTtsStore.getState().speak(GREETING_ID, text);
    if (briefing) localStorage.setItem(BRIEFED_KEY, new Date().toDateString());
    detach();
    const { error, errorId } = useTtsStore.getState();
    if (errorId === GREETING_ID) console.warn('Ultron greeting failed:', error);
  };

  window.addEventListener('pointerdown', cancel, true);
  window.addEventListener('keydown', cancel, true);
  timer = window.setTimeout(attempt, delayMs);
  return cancel;
}
