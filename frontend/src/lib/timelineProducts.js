import { useEffect, useState } from 'react';
import { fetchApi } from './api.js';

// Keep a completed product when a panel is hidden. A new search or changed
// scientific URL has its own lifecycle, independent of the other mission.
export function useTimelineProduct(query, url, enabled, decode) {
  const [product, setProduct] = useState(null);
  const current = product?.query === query && product?.url === url ? product : null;
  const complete = Boolean(current?.frames && !current.building);
  useEffect(() => {
    if (!query || !enabled || complete) return;
    const controller = new AbortController();
    (async () => {
      const onFrames = url.startsWith('/api/wise-stack?') ? frames => {
        if (!controller.signal.aborted) setProduct({ query, url, building: true,
          ...decode({ frames, count: frames.length }), message: `WISE: ${frames.length} epochs · loading…` });
      } : undefined;
      const response = await fetchApi(url, { signal: controller.signal, onFrames });
      if (!response.ok) throw new Error((await response.json()).detail || response.statusText);
      const body = await response.json();
      if (!controller.signal.aborted) setProduct({ query, url, ...decode(body) });
    })().catch(error => {
      if (!controller.signal.aborted) setProduct({ query, url, error: error.message });
    });
    return () => controller.abort();
  }, [query, url, enabled, complete, decode]);
  return current;
}
