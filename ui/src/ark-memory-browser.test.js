import { describe, it, expect, vi, beforeEach } from 'vitest';
import { ArkMemoryBrowser } from './ark-memory-browser.js';

// contract: props -> API query, windowing limit
describe('ark-memory-browser contract', () => {
  beforeEach(() => {
    if (!customElements.get('ark-memory-browser')) customElements.define('ark-memory-browser', ArkMemoryBrowser);
    global.fetch = vi.fn(async (url) => {
      if (url.includes('/api/recall')) return { ok: true, status: 200, json: async () => ({ results: [{ id: 'a', namespace: 'coding', tier: 'episodic', content: 'hi', score: 1.2, created_at: 0 }] }) };
      if (url.includes('/api/graph/ego')) return { ok: true, status: 200, json: async () => ({ center: 'A', hops: 2, nodes: [{ id: 'A', label: 'A', type: 'node', depth: 0 }], edges: [] }) };
      return { ok: false, status: 404, json: async () => ({}) };
    });
  });

  it('builds recall query with namespace and limit', async () => {
    const el = new ArkMemoryBrowser();
    el.setAttribute('api-url', '');
    document.body.appendChild(el);
    await new Promise(r => setTimeout(r, 0));
    el.shadowRoot.getElementById('q').value = 'SQLite';
    el.shadowRoot.getElementById('ns').value = 'coding';
    await el.doRecall();
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/api/recall?q=SQLite'));
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('namespace=coding'));
  });

  it('loads graph window with hops and limit (windowing)', async () => {
    const el = new ArkMemoryBrowser();
    document.body.appendChild(el);
    await new Promise(r => setTimeout(r, 0));
    el.shadowRoot.getElementById('center').value = 'A';
    el.shadowRoot.getElementById('hops').value = '2';
    el.shadowRoot.getElementById('limit').value = '80';
    await el.doGraph();
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/api/graph/ego?center=A'));
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('hops=2'));
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('limit=80'));
  });
});
