import { Chart, registerables } from 'chart.js';
if (!Chart._registered) { Chart.register(...registerables); Chart._registered = true; }
/**
 * <ark-memory-browser> Web Component + standalone app
 * Props: namespace, project, view=list|graph, hops=2, limit=80, center, api-url
 * Dual use: imported as ES module in Agent OS, or auto-registered for standalone /ui.
 * No framework runtime, ~8KB + force-graph ~150KB lazy-loaded for graph view.
 */
const TEMPLATE = `
<style>
:host { display:block; font: 14px system-ui, -apple-system, sans-serif; color: #e6e6e6; background: #0f0f0f; }
.bar { display:flex; gap:8px; padding:8px; border-bottom:1px solid #222; flex-wrap:wrap; }
.bar input, .bar select { background:#1a1a1a; color:#e6e6e6; border:1px solid #333; padding:6px 8px; border-radius:6px; }
.list { padding:8px; max-height:60vh; overflow:auto; }
.item { padding:8px; border:1px solid #222; border-radius:8px; margin-bottom:8px; background:#151515; }
.item small { color:#999; }
.graph { width:100%; height:60vh; border:1px solid #222; border-radius:8px; background:#0a0a0a; }
.controls { display:flex; gap:8px; align-items:center; padding:8px; flex-wrap:wrap; }
</style>
<div class="bar">
  <input id="q" placeholder="search (BM25)" />
  <select id="ns"><option value="">all namespaces</option><option>coding</option><option>music</option><option>art</option><option>visual-media</option><option>planning</option><option>world</option></select>
  <select id="view"><option value="list">list</option><option value="graph">graph</option></select>
  <button id="searchBtn">Recall</button>
</div>
<div class="controls" id="graphControls" style="display:none">
  <label>center <input id="center" placeholder="entity id" size="20"/></label>
  <label>hops <select id="hops"><option>1</option><option selected>2</option><option>3</option></select></label>
  <label>limit <input id="limit" type="number" value="80" min="1" max="200" style="width:70px"/></label>
  <button id="loadGraph">Load window</button>
  <small id="graphMeta"></small>
</div>
<div id="content" class="list"></div>
<div id="graph" class="graph" style="display:none"></div>
`;

function apiBase(el) {
  return el.getAttribute('api-url') || '';
}

async function recall(q, namespace, limit, apiUrl) {
  const p = new URLSearchParams({ q, limit: String(limit) });
  if (namespace) p.set('namespace', namespace);
  const r = await fetch(`${apiUrl}/api/recall?${p}`);
  if (!r.ok) throw new Error(`recall ${r.status}`);
  return (await r.json()).results;
}

async function ego(center, hops, limit, namespace, apiUrl) {
  const p = new URLSearchParams({ center, hops: String(hops), limit: String(limit) });
  if (namespace) p.set('namespace', namespace);
  const r = await fetch(`${apiUrl}/api/graph/ego?${p}`);
  if (!r.ok) throw new Error(`ego ${r.status}`);
  return await r.json();
}

export class ArkMemoryBrowser extends HTMLElement {
  static get observedAttributes() { return ['namespace', 'project', 'view', 'hops', 'limit', 'center', 'api-url']; }

  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this.shadowRoot.innerHTML = TEMPLATE;
    this._graphData = null;
    this._force = null;
  }

  connectedCallback() {
    const r = this.shadowRoot;
    r.getElementById('searchBtn').addEventListener('click', () => this.doRecall());
    r.getElementById('view').addEventListener('change', (e) => this.setView(e.target.value));
    r.getElementById('loadGraph').addEventListener('click', () => this.doGraph());
    // init from attrs
    const ns = this.getAttribute('namespace') || '';
    if (ns && !ns.startsWith('project:')) r.getElementById('ns').value = ns;
    if (this.getAttribute('project')) r.getElementById('ns').value = `project:${this.getAttribute('project')}`;
    r.getElementById('view').value = this.getAttribute('view') || 'list';
    r.getElementById('hops').value = this.getAttribute('hops') || '2';
    r.getElementById('limit').value = this.getAttribute('limit') || '80';
    r.getElementById('center').value = this.getAttribute('center') || '';
    this.setView(r.getElementById('view').value);
    // support embed ?namespace=&view= query passthrough for iframe
    const sp = new URLSearchParams(location.search);
    if (sp.get('embed')) {
      if (sp.get('namespace')) r.getElementById('ns').value = sp.get('namespace');
      if (sp.get('view')) r.getElementById('view').value = sp.get('view');
      this.setView(r.getElementById('view').value);
    }
  }

  attributeChangedCallback() { /* reactive if needed */ }

  setView(v) {
    const r = this.shadowRoot;
    const isGraph = v === 'graph';
    r.getElementById('content').style.display = isGraph ? 'none' : 'block';
    r.getElementById('graph').style.display = isGraph ? 'block' : 'none';
    r.getElementById('graphControls').style.display = isGraph ? 'flex' : 'none';
    if (isGraph && !this._force) this.initGraph();
  }

  async doRecall() {
    const r = this.shadowRoot;
    const q = r.getElementById('q').value.trim();
    if (!q) return;
    const ns = r.getElementById('ns').value;
    const apiUrl = apiBase(this);
    const results = await recall(q, ns, 20, apiUrl);
    const c = r.getElementById('content');
    c.innerHTML = results.length ? results.map(m => `
      <div class="item"><strong>${m.namespace} [${m.tier}]</strong> <small>score ${m.score?.toFixed?.(2) ?? ''}</small><div>${m.content}</div><small>${m.id} · ${new Date(m.created_at*1000).toLocaleString()}</small></div>
    `).join('') : '<small>No results</small>';
  }

  async initGraph() {
    // lazy-load force-graph to keep list view light
    const { default: ForceGraph } = await import('force-graph');
    const el = this.shadowRoot.getElementById('graph');
    this._ForceGraph = ForceGraph;
    this._graphEl = el;
    this._force = ForceGraph()(el);
    this._force.backgroundColor('#0a0a0a');
    this._force.nodeLabel(n => `${n.id} (${n.type})`);
    this._force.onNodeClick(n => {
      this.shadowRoot.getElementById('center').value = n.id;
      this.doGraph();
    });
  }

  async doGraph() {
    const r = this.shadowRoot;
    const center = r.getElementById('center').value.trim();
    if (!center) { r.getElementById('graphMeta').textContent = 'enter center entity id'; return; }
    const hops = parseInt(r.getElementById('hops').value, 10);
    const limit = parseInt(r.getElementById('limit').value, 10);
    const ns = r.getElementById('ns').value;
    const apiUrl = apiBase(this);
    const data = await ego(center, hops, limit, ns, apiUrl);
    // windowed: server already limited to hops+limit, client just renders 80-150 nodes
    this._graphData = data;
    r.getElementById('graphMeta').textContent = `${data.nodes.length} nodes, ${data.edges.length} edges (hops=${data.hops} center=${data.center})`;
    if (this._force) {
      this._force.graphData({
        nodes: data.nodes.map(n => ({ id: n.id, label: n.label, depth: n.depth, type: n.type })),
        links: data.edges.map(e => ({ source: e.src, target: e.dst, label: e.label })),
      });
    }
  }
}

if (!customElements.get('ark-memory-browser')) {
  customElements.define('ark-memory-browser', ArkMemoryBrowser);
}

// standalone boot for /ui
if (document.readyState !== 'loading' && document.getElementById('app')) {
  const app = document.getElementById('app');
  if (app && !app.querySelector('ark-memory-browser')) {
    app.innerHTML = '<ark-memory-browser view="list"></ark-memory-browser>';
  }
}


export class StatsDashboard extends HTMLElement {
    constructor() { super(); this.attachShadow({ mode: 'open' }); }

    connectedCallback() {
        this.shadowRoot.innerHTML = `
            <style>
                .stats-container { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 1rem; padding: 1rem; }
                @media (max-width: 768px) { .stats-container { grid-template-columns: 1fr; } }
                canvas { max-width: 100%; height: auto !important; }
            </style>
            <div class="stats-container">
                <canvas id="tierChart"></canvas>
                <canvas id="timelineChart"></canvas>
            </div>
        `;

        const apiKey = this.getAttribute('api-key') || localStorage.getItem('ark_api_key');
        fetch('/api/stats', { headers: apiKey ? { 'Authorization': `Bearer ${apiKey}` } : {} })
            .then(r => r.json())
            .then(data => {
                new Chart(document.getElementById('tierChart'), {
                    type: 'bar',
                    data: { labels: data.tier_counts.map(t=>t.ns), datasets: [{ label: 'Memories', data: data.tier_counts.map(t=>t.count) }] }
                });
            }).catch(e => console.error('Stats fetch failed:', e));

        fetch('/api/stats/timeline', { headers: apiKey ? { 'Authorization': `Bearer ${apiKey}` } : {} })
            .then(r => r.json())
            .then(data => {
                new Chart(document.getElementById('timelineChart'), {
                    type: 'line',
                    data: { labels: data.timeline.map(d=>d.day), datasets: [{ label: 'Daily Count', data: data.timeline.map(d=>d.count) }] }
                });
            }).catch(e => console.error('Timeline fetch failed:', e));
    }
}
customElements.define('stats-dashboard', StatsDashboard);
