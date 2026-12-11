import { useEffect, useRef, useState } from 'react';
import { fetchApi } from './api.js';
import { decodeMap } from './comparison.js';

export function decodeCell(epoch, payload, index) {
  if (payload.index !== index || payload.count !== epoch.spectra.length) throw new Error('Spectrum cell does not match the selected grid.');
  const columns = Object.entries(payload.maps).map(([name,map]) => [name,decodeMap(map,payload.count)]);
  const spectra = epoch.spectra.map((s,i) => ({...s, arrays:Object.fromEntries(columns.map(([key,values])=>[key,values.subarray(i,i+1)]))}));
  return {...epoch,spectra};
}

export function useSpectrumCell(job, epoch, index) {
  const cache = useRef(new Map());
  const [loaded,setLoaded] = useState(null);
  const url = epoch?.spectra_deferred && index != null ? `/api/detector-comparison/${job}/spectra/${epoch.index}/cell/${index}` : null;
  useEffect(()=>{
    if (!url || cache.current.has(url)) return;
    const controller = new AbortController();
    const timer = setTimeout(async()=>{
      try {
        const response = await fetchApi(url,{signal:controller.signal});
        if (!response.ok) throw new Error(`Spectrum cell unavailable (HTTP ${response.status}).`);
        const cell = decodeCell(epoch, await response.json(), index);
        if (controller.signal.aborted) return;
        if (cache.current.size >= 24) cache.current.delete(cache.current.keys().next().value);
        cache.current.set(url,cell);
        setLoaded({url,cell});
      } catch(e) { if (!controller.signal.aborted) setLoaded({url,error:e.message}); }
    },75);
    return ()=>{clearTimeout(timer);controller.abort();};
  },[url,epoch,index]);
  if (!url) return {epoch,index};
  const cell = cache.current.get(url) || (loaded?.url === url && loaded.cell);
  return cell ? {epoch:cell,index:0} : {epoch,index:null,message:(loaded?.url===url && loaded.error) || 'Loading spectrum at this position…'};
}
