import { fetchApi } from './api.js';
import { useEffect, useState } from 'react';
import { decodeB64Float32, sortPixels } from './render.js';

// Metadata stays in the timeline; only a small working set of pixels is kept.
export const PIXEL_CACHE_SIZE = 32;
const cache = new Map();
const pinned = new Map();
const inFlight = new Map();
export function cachedPixels(frame) {
  if (!frame?.data_url) return frame;
  const pixels = cache.get(frame.data_url);
  return pixels ? { ...frame, ...pixels } : frame;
}
export function rememberPixels(url, payload) {
  const data = decodeB64Float32(payload.data_b64);
  const pixels = { data, sorted: sortPixels(data) };
  if (payload.data2_b64) {
    pixels.data2 = decodeB64Float32(payload.data2_b64);
    pixels.sorted2 = sortPixels(pixels.data2);
  }
  cache.delete(url);
  cache.set(url, pixels);
  for (const key of cache.keys()) {
    if (cache.size <= PIXEL_CACHE_SIZE) break;
    if (!pinned.has(key)) cache.delete(key);
  }
  return pixels;
}
function loadPixels(url) {
  if (cache.has(url)) {
    const pixels = cache.get(url);
    cache.delete(url);
    cache.set(url, pixels);
    return Promise.resolve();
  }
  if (!inFlight.has(url)) {
    const request = fetchApi(url).then(async response => {
      if (!response.ok) throw new Error(`Image download failed (${response.status}). Select the frame again to retry.`);
      rememberPixels(url, await response.json());
    }).finally(() => inFlight.delete(url));
    inFlight.set(url, request);
  }
  return inFlight.get(url);
}

export function useFramePixels(frames, upcoming = []) {
  const [state, setState] = useState({ revision: 0, error: null });
  const urls = [...new Set(frames.filter(Boolean).map(f => f.data_url).filter(Boolean))];
  const key = urls.join('|');
  const ahead = upcoming.map(f => f?.data_url).filter(Boolean);
  const aheadKey = ahead.join('|');
  useEffect(() => {
    let active = true;
    for (const url of urls) pinned.set(url, (pinned.get(url) || 0) + 1);
    setState(s => ({ ...s, error: null }));
    (async () => {
      await Promise.all(urls.map(loadPixels));
      // Another panel may have populated this cache. Recompute contrast as
      // well as pixels when selecting a cached frame; no request is necessary.
      if (active) setState(s => ({ revision: s.revision + 1, error: null }));
    })().catch(error => {
      if (active && error.name !== 'AbortError') setState(s => ({ ...s, error: error.message }));
    });
    return () => {
      active = false;
      for (const url of urls) {
        const count = pinned.get(url) - 1;
        if (count) pinned.set(url, count); else pinned.delete(url);
      }
    };
  }, [key]);
  useEffect(() => {
    // Prefetch only during playback. A failed lookahead is retried and
    // reported by the foreground loader if that frame is selected.
    for (const url of ahead) {
      if (inFlight.size >= 6) break;
      loadPixels(url).catch(() => {});
    }
  }, [aheadKey]);
  return { ...state, loading: urls.some(url => !cache.has(url)), get: cachedPixels };
}
