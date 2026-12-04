// Small Markdown renderer for licenses/README.md only: headings, paragraphs,
// lists, GFM tables, links, inline code and bold. Everything is escaped first.
// It is not a general Markdown parser on purpose (no HTML, images or nesting);
// site/tests checks that the real licenses/README.md renders fully. If that file
// starts to need more, extend the tests first, or render it at build time instead.

const esc = (s) => s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

export function renderMarkdown(src, { resolveLink = (u) => u } = {}) {
  const inline = (text) => {
    const codes = [];
    let s = esc(text).replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
      const href = resolveLink(url.replace(/&amp;/g, '&'));
      const ext = /^https?:/.test(href) ? ' target="_blank" rel="noopener"' : '';
      return `<a href="${esc(href)}"${ext}>${label}</a>`;
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[i]}</code>`);
  };
  const cells = (row) => row.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());

  const lines = src.replace(/\r\n/g, '\n').split('\n');
  const out = [];
  const headings = [];
  let para = [];
  const flush = () => { if (para.length) { out.push(`<p>${inline(para.join(''))}</p>`); para = []; } };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    let m;
    if (!line.trim()) { flush(); continue; }
    if ((m = line.match(/^(#{1,6})\s+(.*)$/))) {
      flush();
      const level = m[1].length;
      const id = 'lic-' + headings.length;
      headings.push({ level, text: m[2], id });
      out.push(`<h${level} id="${id}">${inline(m[2])}</h${level}>`);
    } else if (line.startsWith('|') && /^\|?\s*:?-{3,}/.test(lines[i + 1] || '')) {
      flush();
      const head = cells(line);
      i += 1;
      const rows = [];
      while (i + 1 < lines.length && lines[i + 1].startsWith('|')) rows.push(cells(lines[++i]));
      out.push('<div class="table"><table><thead><tr>' + head.map((h) => `<th>${inline(h)}</th>`).join('') +
        '</tr></thead><tbody>' + rows.map((r) => '<tr>' + r.map((c) => `<td>${inline(c)}</td>`).join('') + '</tr>').join('') +
        '</tbody></table></div>');
    } else if (/^\s*[-*]\s+/.test(line)) {
      flush();
      const items = [line];
      while (i + 1 < lines.length && /^\s*[-*]\s+/.test(lines[i + 1])) items.push(lines[++i]);
      out.push('<ul>' + items.map((it) => `<li>${inline(it.replace(/^\s*[-*]\s+/, ''))}</li>`).join('') + '</ul>');
    } else {
      // Japanese text wraps without spaces; join soft breaks directly.
      para.push(line.trim());
    }
  }
  flush();
  return { html: out.join('\n'), headings };
}

/** Link resolver for licenses/README.md: relative links point into the repository on GitHub. */
export function repoLinkResolver(repo) {
  return (u) => /^(https?:|#)/.test(u) ? u : `${repo}/blob/main/${new URL(u, 'https://x/licenses/').pathname.slice(1)}`;
}
