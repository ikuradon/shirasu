// The report map: self-drawn SVG from the bundled area data (site/map/), no tiles, no library.
// Data is read only when the map comes into view; municipalities and rivers only when a post names them.
import { WIDTH, HEIGHT, features, project, kmToUnits } from './topo.js';
import { LAYER, areaIndex, cityFiles, typhoonTracks } from './map-model.js';

const SVG = 'http://www.w3.org/2000/svg';
const BASE_FILES = ['base', 'marine', 'tsunami', 'land'];
const MIN_ZOOM_WIDTH = WIDTH / 12;
const DEPTH = { marine: 0, pref: 1, city: 3 };

const el = (name, attrs = {}) => {
  const node = document.createElementNS(SVG, name);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
};

export class ReportMap {
  /**
   * @param {{svg: SVGSVGElement, base: string, color: (family: string) => string,
   *          onSelect: (selection: {title: string, items: object[]} | null) => void,
   *          onState: (state: string) => void}} opts
   */
  constructor({ svg, base = 'map/', color, onSelect, onState }) {
    this.svg = svg;
    this.base = base;
    this.color = color;
    this.onSelect = onSelect;
    this.onState = onState;
    this.layers = new Map();      // layer -> Map(code -> feature)
    this.loading = new Map();     // file -> promise
    this.groups = {};
    this.volcanoes = {};
    this.records = [];
    this.selected = null;
    this.view = { x: 0, y: 0, w: WIDTH, h: HEIGHT };
    this.pointers = new Map();
    svg.setAttribute('viewBox', `0 0 ${WIDTH} ${HEIGHT}`);
    this.g = {};
    for (const name of ['land', 'outline', 'areas', 'lines', 'points']) {
      this.g[name] = el('g', { class: `m-${name}` });
      svg.append(this.g[name]);
    }
    svg.addEventListener('click', (ev) => this.click(ev));
    svg.addEventListener('keydown', (ev) => {
      if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.dataset?.key) { ev.preventDefault(); this.select(ev.target.dataset.key); }
    });
    this.gestures();
  }

  // ---- data -------------------------------------------------------------------
  fetchJson(file) {
    if (!this.loading.has(file)) {
      this.loading.set(file, fetch(this.base + file).then((res) => {
        if (!res.ok) throw new Error(`${file}: ${res.status}`);
        return res.json();
      }));
    }
    return this.loading.get(file);
  }

  addLayer(name, topology) {
    const layer = this.layers.get(name) || new Map();
    for (const f of features(topology)) if (f.code) layer.set(f.code, f);
    this.layers.set(name, layer);
    return layer;
  }

  /** Read the area data shown first (about 75 KB with gzip). */
  async start() {
    if (this.started) return this.started;
    this.onState('loading');
    this.started = Promise.all([
      ...BASE_FILES.map((name) => this.fetchJson(`${name}.json`)),
      this.fetchJson('groups.json'),
      this.fetchJson('volcano.json'),
    ]).then(([base, marine, tsunami, land, groups, volcanoes]) => {
      for (const f of features(land)) this.g.land.append(el('path', { d: f.path }));
      for (const f of features(base)) {
        const layer = this.layers.get(f.object) || new Map();
        layer.set(f.code, f);
        this.layers.set(f.object, layer);
        if (f.object === 'prefectures') this.g.outline.append(el('path', { d: f.path }));
      }
      this.addLayer('marine', marine);
      this.addLayer('tsunami', tsunami);
      this.groups = groups;
      this.volcanoes = volcanoes;
      this.onState('ready');
      this.draw();
    }, (error) => { this.onState('error'); throw error; });
    return this.started;
  }

  /** Municipality and river shapes, read when a shown post names them. */
  async need(index) {
    const files = cityFiles(index).filter((p) => !this.loading.has(`city/${p}.json`)).map((p) => `city/${p}.json`);
    if ([...index.keys()].some((k) => k.startsWith('flood:')) && !this.loading.has('flood.json')) files.push('flood.json');
    if (!files.length) return;
    const results = await Promise.allSettled(files.map((f) => this.fetchJson(f)));
    results.forEach((r, i) => {
      if (r.status !== 'fulfilled') return;
      this.addLayer(files[i] === 'flood.json' ? 'flood' : 'city', r.value);
    });
    this.draw();
  }

  feature(system, code) {
    return this.layers.get(LAYER[system])?.get(code) || null;
  }

  // ---- drawing --------------------------------------------------------------------
  /** Show these posts (already filtered by the page): areas, points and their lists. */
  show(records) {
    this.records = records;
    if (this.layers.size) this.draw();
  }

  draw() {
    const index = areaIndex(this.records, this.groups);
    this.index = index;
    this.need(index);
    const areas = [];
    const lines = [];
    for (const [key, items] of index) {
      const { record, area } = items[0];
      const f = this.feature(area.system, area.code);
      if (!f) continue;
      const path = el('path', { d: f.path, 'data-key': key, tabindex: '0', role: 'button' });
      path.setAttribute('aria-label', `${f.name} ${items.length}件`);
      const classes = ['area', f.closed ? 'fill' : 'line'];
      if (area.system === 'marine') classes.push('sea');
      if (record.map.cleared) classes.push('cleared');
      if (record.map.truncated && record.map.byPrefecture) classes.push('approx');
      if (this.selected === key) classes.push('selected');
      path.setAttribute('class', classes.join(' '));
      path.style.setProperty('--c', this.color(record.map.family));
      (f.closed ? areas : lines).push([DEPTH[area.system] ?? 2, path]);
    }
    // Sea areas first, then prefectures, other areas and municipalities; lines on top.
    areas.sort((a, b) => a[0] - b[0]);
    this.g.areas.replaceChildren(...areas.map(([, p]) => p));
    this.g.lines.replaceChildren(...lines.map(([, p]) => p));
    this.drawPoints();
    if (this.selected) this.select(this.selected, { keep: true });
  }

  /** Marks keep their size on screen while zooming. */
  unit() {
    const width = this.svg.clientWidth || WIDTH;
    return this.view.w / width;
  }

  drawPoints() {
    const u = this.unit();
    const nodes = [];
    for (const r of [...this.records].sort((a, b) => a.created_at - b.created_at)) {
      const m = r.map;
      if (!m) continue;
      const mark = (node, key) => {
        node.setAttribute('data-key', key);
        node.setAttribute('tabindex', '0');
        node.setAttribute('role', 'button');
        node.style.setProperty('--c', this.color(m.family));
        if (this.selected === key) node.classList.add('selected');
        nodes.push(node);
      };
      for (const v of m.volcanoes) {
        const at = this.volcanoes[v.code];
        if (!at) continue;
        const [x, y] = project(at[0], at[1]);
        const s = 7 * u;
        const node = el('path', { class: 'pt volcano', d: `M${x} ${y - s}L${x + s} ${y + s * 0.8}L${x - s} ${y + s * 0.8}Z` });
        node.setAttribute('aria-label', `${at[2]}`);
        mark(node, `volcano:${v.code}`);
      }
      for (const p of m.points) {
        const [x, y] = project(p.lon, p.lat);
        if (p.kind === 'hypocenter') {
          const s = 7 * u;
          const node = el('path', { class: 'pt hypocenter', d: `M${x - s} ${y - s}L${x + s} ${y + s}M${x - s} ${y + s}L${x + s} ${y - s}` });
          node.setAttribute('aria-label', '震源');
          mark(node, `post:${r.id}`);
        } else if (p.kind === 'ellipse') {
          const [major, minor, azimuth] = p.values.map(Number);
          const rx = Math.max(kmToUnits(major || 0), 5 * u);
          const ry = Math.max(kmToUnits(minor || 0), 5 * u);
          const node = el('ellipse', { class: 'pt ellipse', cx: x, cy: y, rx, ry, transform: `rotate(${(azimuth || 0) - 90} ${x} ${y})` });
          node.setAttribute('aria-label', '対象範囲（楕円）');
          mark(node, `post:${r.id}`);
        }
      }
      for (const track of typhoonTracks(m.points)) {
        const xy = track.map((p) => project(p.lon, p.lat));
        const g = el('g', { class: 'pt typhoon' });
        if (xy.length > 1) g.append(el('path', { class: 'track', d: xy.map(([x, y], i) => `${i ? 'L' : 'M'}${x} ${y}`).join('') }));
        track.forEach((p, i) => {
          const [x, y] = xy[i];
          g.append(el('circle', { cx: x, cy: y, r: (i ? 4 : 6) * u, class: p.values[1] === '1' ? 'now' : 'forecast' }));
        });
        g.setAttribute('aria-label', `台風 第${track[0].values[0]}号`);
        mark(g, `post:${r.id}`);
      }
    }
    this.g.points.replaceChildren(...nodes);
  }

  // ---- selection ---------------------------------------------------------------------
  click(ev) {
    if (this.dragged) { this.dragged = false; return; }
    const target = ev.target.closest('[data-key]');
    this.select(target ? target.dataset.key : null);
  }

  select(key, { keep = false } = {}) {
    if (!keep && key === this.selected) key = null;
    this.selected = key;
    for (const n of this.svg.querySelectorAll('.selected')) n.classList.remove('selected');
    if (!key) { this.onSelect(null); return; }
    for (const n of this.svg.querySelectorAll(`[data-key="${CSS.escape(key)}"]`)) n.classList.add('selected');
    let title = '';
    let items = [];
    if (key.startsWith('post:')) {
      const r = this.records.find((x) => `post:${x.id}` === key);
      items = r ? [{ record: r, area: null }] : [];
    } else if (key.startsWith('volcano:')) {
      const code = key.slice(8);
      title = this.volcanoes[code]?.[2] || `火山 ${code}`;
      items = this.records.filter((r) => r.map?.volcanoes.some((v) => v.code === code)).map((record) => ({ record, area: null }))
        .sort((a, b) => b.record.created_at - a.record.created_at);
    } else {
      const [system, code] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)];
      title = this.feature(system, code)?.name || key;
      items = this.index?.get(key) || [];
    }
    if (!items.length) { this.selected = null; this.onSelect(null); return; }
    this.onSelect({ key, title, items });
  }

  // ---- zoom and pan ------------------------------------------------------------------
  setView(v) {
    const w = Math.min(WIDTH, Math.max(MIN_ZOOM_WIDTH, v.w));
    const h = (w * HEIGHT) / WIDTH;
    const x = Math.min(WIDTH - w, Math.max(0, v.x));
    const y = Math.min(HEIGHT - h, Math.max(0, v.y));
    this.view = { x, y, w, h };
    this.svg.setAttribute('viewBox', `${x.toFixed(1)} ${y.toFixed(1)} ${w.toFixed(1)} ${h.toFixed(1)}`);
    this.svg.classList.toggle('zoomed', w < WIDTH);
    clearTimeout(this.pointTimer);
    this.pointTimer = setTimeout(() => this.drawPoints(), 60);
  }

  /** Zoom by `factor` (<1 zooms in) around an SVG point (the centre by default). */
  zoom(factor, cx = this.view.x + this.view.w / 2, cy = this.view.y + this.view.h / 2) {
    const w = this.view.w * factor;
    const h = this.view.h * factor;
    this.setView({ x: cx - ((cx - this.view.x) * w) / this.view.w, y: cy - ((cy - this.view.y) * h) / this.view.h, w, h });
  }

  reset() { this.setView({ x: 0, y: 0, w: WIDTH, h: HEIGHT }); }

  toSvg(ev) {
    const rect = this.svg.getBoundingClientRect();
    return [this.view.x + ((ev.clientX - rect.left) / rect.width) * this.view.w, this.view.y + ((ev.clientY - rect.top) / rect.height) * this.view.h];
  }

  gestures() {
    const svg = this.svg;
    svg.addEventListener('wheel', (ev) => {
      // Only with Ctrl/⌘ (or a trackpad pinch, which sets ctrlKey): a plain wheel scrolls the page.
      if (!ev.ctrlKey && !ev.metaKey) return;
      ev.preventDefault();
      const [x, y] = this.toSvg(ev);
      this.zoom(Math.exp(ev.deltaY * 0.002), x, y);
    }, { passive: false });
    svg.addEventListener('pointerdown', (ev) => {
      this.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
      this.moved = 0;
    });
    svg.addEventListener('pointermove', (ev) => {
      const last = this.pointers.get(ev.pointerId);
      if (!last) return;
      const rect = svg.getBoundingClientRect();
      if (this.pointers.size === 2) {
        const [a, b] = [...this.pointers.values()];
        const before = Math.hypot(a.x - b.x, a.y - b.y);
        last.x = ev.clientX; last.y = ev.clientY;
        const after = Math.hypot(a.x - b.x, a.y - b.y);
        if (before > 0 && after > 0) {
          const mid = this.toSvg({ clientX: (a.x + b.x) / 2, clientY: (a.y + b.y) / 2 });
          this.zoom(before / after, ...mid);
        }
        this.moved += 10;
        return;
      }
      const dx = ev.clientX - last.x;
      const dy = ev.clientY - last.y;
      last.x = ev.clientX; last.y = ev.clientY;
      if (this.view.w >= WIDTH) return;   // not zoomed: the page scrolls
      this.moved += Math.abs(dx) + Math.abs(dy);
      if (this.moved > 6) svg.setPointerCapture?.(ev.pointerId);
      this.setView({ ...this.view, x: this.view.x - (dx / rect.width) * this.view.w, y: this.view.y - (dy / rect.height) * this.view.h });
    });
    const end = (ev) => {
      this.pointers.delete(ev.pointerId);
      if (this.moved > 6) this.dragged = true;
    };
    svg.addEventListener('pointerup', end);
    svg.addEventListener('pointercancel', end);
    new ResizeObserver(() => this.drawPoints()).observe(svg);
  }
}
