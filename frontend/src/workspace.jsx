import { createRoot } from 'react-dom/client';
import { useEffect, useRef, useState } from 'react';
import App from './App.jsx';
import DetectorComparison from './components/DetectorComparison.jsx';
import LocalSaveStatus from './components/LocalSaveStatus.jsx';
import { targetSpec } from './lib/research.js';
import { readWorkspace, workspaceLink } from './lib/workspace.js';
import './styles.css';
import './timeline.css';
import './workspace.css';

function TargetWorkspace() {
  const [initial] = useState(() => readWorkspace(window.location.hash));
  const [tab, select] = useState(initial.tab);
  const [pin, setPin] = useState(null);
  const views = useRef({ ...initial.recipes });
  const active = useRef(tab);
  const buttons = useRef({});
  function writeUrl() {
    const tools = Object.fromEntries(Object.entries(views.current).map(([name, hash]) => [name, { hash }]));
    window.history.replaceState(null, '', workspaceLink({ ...initial.target, tools }, active.current));
  }
  function viewChanged(name, hash) {
    views.current[name] = hash;
    writeUrl();
  }
  function choose(name) {
    active.current = name;
    select(name);
    writeUrl();
  }
  function changeField(name, spec, hash) {
    const target = targetSpec(spec);
    const current = targetSpec(initial.target);
    if (Object.keys(target).every(key => target[key] === current[key])) return false;
    window.history.pushState(null, '', workspaceLink({ ...target, tools: { [name]: { hash } } }, name));
    window.location.reload();
    return true;
  }
  useEffect(() => {
    const restore = () => window.location.reload();
    window.addEventListener('hashchange', restore);
    return () => window.removeEventListener('hashchange', restore);
  }, []);
  const { ra, dec, size } = initial.target;
  if ([ra, dec, size].some(value => !value?.trim() || !Number.isFinite(Number(value))) ||
      Number(ra) < 0 || Number(ra) >= 360 || Math.abs(Number(dec)) > 90 || Number(size) <= 0) {
    return <main className="target-workspace-nav"><p>Choose a valid sky field to open this workspace.</p><a href="index.html">Research library</a></main>;
  }
  const labels = { timeline: 'WISE → SPHEREx', detectors: 'Detectors & spectrum' };
  return <div className="target-workspace">
    <LocalSaveStatus />
    <nav className="target-workspace-nav" aria-label="Target workspace">
      <a href="index.html">Research library</a>
      <div role="tablist" aria-label="Target views">
        {Object.entries(labels).map(([name, label]) => <button key={name} ref={el => { buttons.current[name] = el; }}
          role="tab" id={'tab-' + name} aria-controls={'view-' + name} aria-selected={tab === name}
          tabIndex={tab === name ? 0 : -1} onClick={() => choose(name)} onKeyDown={event => {
            if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
            event.preventDefault();
            const next = event.key === 'Home' ? 'timeline' : event.key === 'End' ? 'detectors' : name === 'timeline' ? 'detectors' : 'timeline';
            choose(next); buttons.current[next].focus();
          }}>{label}</button>)}
      </div>
    </nav>
    <div role="tabpanel" id="view-timeline" aria-labelledby="tab-timeline" hidden={tab !== 'timeline'}>
      <App visible={tab === 'timeline'} initialHash={initial.recipes.timeline} onViewHash={hash => viewChanged('timeline', hash)}
        onTarget={(spec, hash) => changeField('timeline', spec, hash)}
        onSpectrum={(ra, dec) => { setPin({ ra, dec }); choose('detectors'); }} />
    </div>
    <div role="tabpanel" id="view-detectors" aria-labelledby="tab-detectors" hidden={tab !== 'detectors'}>
      <DetectorComparison visible={tab === 'detectors'} initialHash={initial.recipes.detectors} onViewHash={hash => viewChanged('detectors', hash)}
        onTarget={(spec, hash) => changeField('detectors', spec, hash)} requestedPin={pin} />
    </div>
  </div>;
}

createRoot(document.getElementById('root')).render(<TargetWorkspace />);
