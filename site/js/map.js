// The report map: self-drawn SVG from the bundled area data (site/map/), no tiles, no library.
// Data is read only when the map comes into view; municipalities and rivers only when a post names them.
// Areas and marks are not in the Tab order (there can be hundreds): the list beside the map
// (js/../app.js) offers the same choices to the keyboard and screen readers.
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
const inView = ([x, y]) => x >= 0 && x <= WIDTH && y >= 0 && y <= HEIGHT;

export class ReportMap {
  /**
   * @param {{svg: SVGSVGElement, base?: string, color: (family: string) => string,
   *          muted?: (family: string) => boolean,
   *          onSelect: (selection: {key: string, title: string, items: object[]} | null) => void,
   *          onState: (state: 'loading' | 'ready' | 'error') => void,
   *          onDrawn: (result: {choices: object[], drawn: Set<string>, failed: string[]}) => void}} opts
   */
  constructor({ svg, base = 'map/', color, muted = () => false, onSelect, onState, onDrawn }) {
    this.svg = svg;
    this.base = base;
    this.color = color;
    this.muted = muted;
    this.onSelect = onSelect;
    this.onState = onState;
    this.onDrawn = onDrawn;
    this.layers = new Map();      // layer -> Map(code -> feature)
    this.loading = new Map();     // file -> promise (removed again when it fails, so it can be retried)
    this.failed = new Set();      // files that could not be read
    this.groups = {};
    this.volcanoes = {};
    this.records = [];
    this.index = new Map();
    this.choices = [];
    this.selected = null;
    this.view = { x: 0, y: 0, w: WIDTH, h: HEIGHT };
    this.pointers = new Map();
    svg.setAttribute('viewBox', `0 0 ${WIDTH} ${HEIGHT}`);
    this.g = {};
    for (const name of ['land', 'outline', 'areas', 'lines', 'latest', 'points']) {
      this.g[name] = el('g', { class: `m-${name}` });
      svg.append(this.g[name]);
    }
    svg.addEventListener('click', (ev) => this.click(ev));
    this.gestures();
  }

  // ---- data -------------------------------------------------------------------
  fetchJson(file) {
    if (!this.loading.has(file)) {
      const p = fetch(this.base + file).then((res) => {
        if (!res.ok) throw new Error(`${file}: ${res.status}`);
        return res.json();
      });
      p.then(() => this.failed.delete(file), () => { this.loading.delete(file); this.failed.add(file); });
      this.loading.set(file, p);
    }
    return this.loading.get(file);
  }

  addLayer(name, topology) {
    const layer = this.layers.get(name) || new Map();
    for (const f of features(topology)) if (f.code) layer.set(f.code, f);
    this.layers.set(name, layer);
    return layer;
  }

  /** Read the area data shown first (about 93 KB with gzip). A failure can be retried. */
  start() {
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
    }, (error) => {
      this.started = null;
      this.onState('error');
      throw error;
    });
    return this.started;
  }

  /** Try again what could not be read. */
  retry() {
    if (!this.layers.size) return this.start().catch(() => {});
    this.failed.clear();
    this.draw();
    return Promise.resolve();
  }

  /** Municipality and river shapes, read when a shown post names them; a failed file is reported, not hidden. */
  async need(index) {
    const files = cityFiles(index).map((p) => `city/${p}.json`);
    if ([...index.keys()].some((k) => k.startsWith('flood:'))) files.push('flood.json');
    const wanted = files.filter((f) => !this.loading.has(f) && !this.failed.has(f));
    if (!wanted.length) return;
    const results = await Promise.allSettled(wanted.map((f) => this.fetchJson(f)));
    results.forEach((r, i) => {
      if (r.status !== 'fulfilled') return;
      try {
        this.addLayer(wanted[i] === 'flood.json' ? 'flood' : 'city', r.value);
      } catch {
        // Read but not a usable topology: report it and allow a retry, like a failed read.
        this.loading.delete(wanted[i]);
        this.failed.add(wanted[i]);
      }
    });
    this.draw();
  }

  feature(system, code) {
    return Object.hasOwn(LAYER, system) ? this.layers.get(LAYER[system])?.get(code) || null : null;
  }

  // ---- drawing --------------------------------------------------------------------
  /** Show these posts (already filtered by the page): areas, points and their lists. */
  show(records, { glow = new Map(), latest = null } = {}) {
    this.records = records;
    this.latest = latest;  // id of the post whose areas and marks keep a thick edge (the time-lapse's last)
    this.glow = glow;      // id -> ms since the post arrived: its areas and marks glow (style.css)
    if (this.layers.size) this.draw();
  }

  draw() {
    const index = areaIndex(this.records, this.groups);
    this.index = index;
    this.need(index);
    const areas = [];
    const lines = [];
    const choices = [];
    const drawn = new Set();      // ids of posts with something on the map
    const edges = [];             // the latest post's areas again, above everything, edge only
    for (const [key, items] of index) {
      const { record, area } = items[0];
      const f = this.feature(area.system, area.code);
      if (!f) continue;
      for (const item of items) drawn.add(item.record.id);
      const path = el('path', { d: f.path, 'data-key': key });
      const classes = ['area', f.closed ? 'fill' : 'line'];
      if (area.system === 'marine') classes.push('sea');
      if (this.muted(record.map.family)) classes.push('muted');
      if (record.map.cleared) classes.push('cleared');
      if (record.map.truncated && record.map.byPrefecture) classes.push('approx');
      if (this.selected === key) classes.push('selected');
      path.setAttribute('class', classes.join(' '));
      this.glowOn(path, items.map((item) => item.record.id));
      path.style.setProperty('--c', this.color(record.map.family));
      (f.closed ? areas : lines).push([DEPTH[area.system] ?? 2, path]);
      if (items.some((item) => item.record.id === this.latest)) {
        edges.push(el('path', { d: f.path, class: f.closed ? 'fill' : 'line', 'data-latest': key }));
      }
      choices.push({ key, name: f.name, family: record.map.family, count: items.length, latest: record.created_at });
    }
    // Sea areas first, then prefectures, other areas and municipalities; lines on top.
    areas.sort((a, b) => a[0] - b[0]);
    this.g.areas.replaceChildren(...areas.map(([, p]) => p));
    this.g.lines.replaceChildren(...lines.map(([, p]) => p));
    this.g.latest.replaceChildren(...edges);
    choices.push(...this.drawPoints(drawn));
    this.choices = choices.sort((a, b) => b.latest - a.latest || (a.name < b.name ? -1 : 1));
    if (this.selected) this.select(this.selected, { keep: true });
    this.onDrawn({ choices: this.choices, drawn, failed: [...this.failed] });
  }

  /**
   * A shape named by a post that just arrived glows once. Shapes are redrawn often, so the
   * animation starts as far in as the post's age: a redraw continues it instead of restarting it.
   */
  glowOn(node, ids) {
    const ages = ids.map((id) => this.glow?.get(id)).filter((age) => age !== undefined);
    if (!ages.length) return;
    node.classList.add('glow');
    node.style.setProperty('animation-delay', `-${Math.round(Math.min(...ages))}ms`);
  }

  /** Marks keep their size on screen while zooming. */
  unit() {
    // The width comes from the ResizeObserver (gestures()): reading clientWidth here forced a layout
    // in the middle of every redraw.
    return this.view.w / (this.width || WIDTH);
  }

  /** Draw the marks; adds the ids of posts with a mark to `drawn` and returns the marks as choices. */
  drawPoints(drawn = new Set()) {
    const u = this.unit();
    const nodes = [];
    const choices = new Map();
    for (const r of [...this.records].sort((a, b) => a.created_at - b.created_at)) {
      const m = r.map;
      if (!m) continue;
      const mark = (node, key, name) => {
        node.setAttribute('data-key', key);
        node.style.setProperty('--c', this.color(m.family));
        if (this.selected === key) node.classList.add('selected');
        this.glowOn(node, [r.id]);
        if (r.id === this.latest) node.classList.add('latest');
        nodes.push(node);
        drawn.add(r.id);
        const c = choices.get(key);
        choices.set(key, { key, name, family: m.family, count: (c?.count || 0) + 1, latest: r.created_at });
      };
      for (const v of m.volcanoes) {
        const at = Object.hasOwn(this.volcanoes, v.code) ? this.volcanoes[v.code] : null;
        if (!at) continue;
        const [x, y] = project(at[0], at[1]);
        if (!inView([x, y])) continue;
        const s = 7 * u;
        mark(el('path', { class: 'pt volcano', d: `M${x} ${y - s}L${x + s} ${y + s * 0.8}L${x - s} ${y + s * 0.8}Z` }),
          `volcano:${v.code}`, at[2]);
      }
      for (const p of m.points) {
        const [x, y] = project(p.lon, p.lat);
        if (!inView([x, y])) continue;
        if (p.kind === 'hypocenter') {
          const s = 7 * u;
          mark(el('path', { class: 'pt hypocenter', d: `M${x - s} ${y - s}L${x + s} ${y + s}M${x - s} ${y + s}L${x + s} ${y - s}` }),
            `post:${r.id}`, `震源（${r.title}）`);
        } else if (p.kind === 'ellipse') {
          const [major, minor, azimuth] = p.values.map(Number);
          const rx = Math.max(kmToUnits(major), 5 * u);
          const ry = Math.max(kmToUnits(minor), 5 * u);
          mark(el('ellipse', { class: 'pt ellipse', cx: x, cy: y, rx, ry, transform: `rotate(${azimuth - 90} ${x} ${y})` }),
            `post:${r.id}`, `対象範囲（${r.title}）`);
        }
      }
      for (const track of typhoonTracks(m.points)) {
        const xy = track.map((p) => project(p.lon, p.lat));
        if (!xy.some(inView)) continue;
        const g = el('g', { class: 'pt typhoon' });
        if (xy.length > 1) g.append(el('path', { class: 'track', d: xy.map(([x, y], i) => `${i ? 'L' : 'M'}${x} ${y}`).join('') }));
        track.forEach((p, i) => {
          const [x, y] = xy[i];
          g.append(el('circle', { cx: x, cy: y, r: (i ? 4 : 6) * u, class: p.values[1] === '1' ? 'now' : 'forecast' }));
        });
        mark(g, `post:${r.id}`, `台風 第${track[0].values[0]}号の進路`);
      }
    }
    this.g.points.replaceChildren(...nodes);
    return [...choices.values()];
  }

  // ---- selection ---------------------------------------------------------------------
  click(ev) {
    if (this.dragged) { this.dragged = false; return; }
    const target = ev.target.closest('[data-key]');
    this.select(target ? target.dataset.key : null);
  }

  /** Select an area or mark by key (or clear with null); `keep` re-selects after a redraw. */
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
      title = (Object.hasOwn(this.volcanoes, code) && this.volcanoes[code][2]) || `火山 ${code}`;
      items = this.records.filter((r) => r.map?.volcanoes.some((v) => v.code === code)).map((record) => ({ record, area: null }))
        .sort((a, b) => b.record.created_at - a.record.created_at);
    } else {
      const [system, code] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)];
      title = this.feature(system, code)?.name || key;
      items = this.index.get(key) || [];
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
    new ResizeObserver((entries) => {
      this.width = entries.at(-1).contentRect.width;
      this.drawPoints();
    }).observe(svg);
  }
}
