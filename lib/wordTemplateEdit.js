// ----------------------------------------------------------------
// Edits to a Word template's word/document.xml for the online template editor
// (components/WordTemplateEditor.js): change a paragraph's text while keeping
// its formatting, make a table row repeat, remove rows and paragraphs.
//
// Works on a parsed XML Document using only what both the browser's DOM and
// @xmldom/xmldom (the tests) have. Kept free of imports.
// ----------------------------------------------------------------

const W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main';
const XML_NS = 'http://www.w3.org/XML/1998/namespace';

const isW = (n, name) => !!n && n.nodeType === 1 && n.namespaceURI === W && n.localName === name;
const all = (n, name) => Array.from(n.getElementsByTagNameNS(W, name));
const kids = (n, name) => Array.from(n.childNodes).filter((c) => isW(c, name));

/** Nearest ancestor <w:name>, or null. */
function up(node, name) {
  let n = node.parentNode;
  while (n && !isW(n, name)) n = n.parentNode;
  return n || null;
}

/**
 * The paragraphs that can be edited, in document order. Text boxes are left
 * out: Word stores each twice (a drawing and its older fallback), so changing
 * one copy would leave the file disagreeing with itself.
 */
export function editableParagraphs(doc) {
  return all(doc, 'p').filter((p) => !up(p, 'txbxContent'));
}

const ownTexts = (p) => all(p, 't').filter((t) => up(t, 'p') === p);

export function paragraphText(p) {
  return ownTexts(p).map((t) => t.textContent).join('');
}

function setText(t, value) {
  t.textContent = value;
  t.setAttributeNS(XML_NS, 'xml:space', 'preserve');
}

/**
 * Give a paragraph new text. Only the part that differs is replaced, in the
 * run it starts in, so a bold label stays bold and the rest stays as it was.
 */
export function setParagraphText(p, value) {
  const texts = ownTexts(p);
  const old = texts.map((t) => t.textContent).join('');
  if (old === value) return;
  if (!texts.length) {
    const doc = p.ownerDocument;
    const run = doc.createElementNS(W, 'w:r');
    // An empty paragraph's look is kept on its paragraph mark.
    const mark = kids(p, 'pPr').flatMap((x) => kids(x, 'rPr'))[0];
    if (mark) {
      const rPr = doc.createElementNS(W, 'w:rPr');
      Array.from(mark.childNodes).filter((c) => !['ins', 'del', 'moveFrom', 'moveTo', 'rPrChange'].includes(c.localName))
        .forEach((c) => rPr.appendChild(c.cloneNode(true)));
      run.appendChild(rPr);
    }
    const t = doc.createElementNS(W, 'w:t');
    setText(t, value);
    run.appendChild(t);
    p.appendChild(run);
    return;
  }
  let a = 0;
  while (a < old.length && a < value.length && old[a] === value[a]) a += 1;
  if (/[\uD800-\uDBFF]/.test(old[a - 1] || '')) a -= 1;          // never cut a character in half
  let b = 0;
  while (b < old.length - a && b < value.length - a && old[old.length - 1 - b] === value[value.length - 1 - b]) b += 1;
  if (/[\uDC00-\uDFFF]/.test(old[old.length - b] || '')) b -= 1;
  const end = old.length - b;
  const added = value.slice(a, value.length - b);
  let pos = 0;
  let done = false;
  texts.forEach((t) => {
    const s = t.textContent;
    const from = pos;
    const to = pos + s.length;
    pos = to;
    // The run holding the first replaced character; a pure insertion goes with the text before it.
    const here = !done && (a === end ? a <= to : a < to);
    if (!here && (to <= a || from >= end)) return;
    const next = s.slice(0, Math.max(0, a - from)) + (here ? added : '') + s.slice(Math.max(0, Math.min(s.length, end - from)));
    if (here) done = true;
    if (next !== s) setText(t, next);
  });
}

// ---- table rows ----

/** The table row a paragraph is in, or null. */
export const rowOf = (p) => up(p, 'tr');

const rowParagraphs = (tr) => all(tr, 'p').filter((p) => !up(p, 'txbxContent'));

/** Which of `loops` (names) this row repeats for, or ''. */
export function rowLoop(tr, loops) {
  const text = rowParagraphs(tr).map(paragraphText).join('\n');
  return loops.find((n) => text.includes(`{{#${n}}}`) && text.includes(`{{/${n}}}`)) || '';
}

/** A loop repeats the row only when its marks sit in different cells. */
export const canLoop = (tr) => kids(tr, 'tc').length > 1;

/** Make a row repeat for `name` ('' = not repeat), replacing any loop of `loops` it has. */
export function setRowLoop(tr, name, loops) {
  const now = rowLoop(tr, loops);
  if (now) {
    rowParagraphs(tr).forEach((p) => setParagraphText(p,
      paragraphText(p).split(`{{#${now}}}`).join('').split(`{{/${now}}}`).join('')));
  }
  if (!name || !canLoop(tr)) return;
  const ps = rowParagraphs(tr);
  const first = ps[0];
  const last = ps[ps.length - 1];
  setParagraphText(first, `{{#${name}}}${paragraphText(first)}`);
  setParagraphText(last, `${paragraphText(last)}{{/${name}}}`);
}

/** Remove a row; false when it is its table's only one. */
export function removeRow(tr) {
  const siblings = kids(tr.parentNode, 'tr');
  if (siblings.length < 2) return false;
  tr.parentNode.removeChild(tr);
  return true;
}

/** Remove a paragraph; false when Word needs it there (a cell's last one, a section's end). */
export function removeParagraph(p) {
  const box = p.parentNode;
  if (all(p, 'sectPr').length) return false;
  if (isW(box, 'tc')) {
    // A cell must end with a paragraph.
    const blocks = Array.from(box.childNodes).filter((c) => isW(c, 'p') || isW(c, 'tbl'));
    const i = blocks.indexOf(p);
    if (blocks.length < 2 || (i === blocks.length - 1 && !isW(blocks[i - 1], 'p'))) return false;
  }
  box.removeChild(p);
  return true;
}

/**
 * A copy of the document for the preview, each editable paragraph starting
 * with a bookmark `${prefix}${index}` — docx-preview renders it as an element
 * with that id, which is how a click finds its paragraph.
 */
export function withAnchors(doc, prefix) {
  const copy = doc.cloneNode(true);
  editableParagraphs(copy).forEach((p, i) => {
    const mark = copy.createElementNS(W, 'w:bookmarkStart');
    mark.setAttributeNS(W, 'w:id', String(900000 + i));
    mark.setAttributeNS(W, 'w:name', `${prefix}${i}`);
    const pPr = kids(p, 'pPr')[0];
    p.insertBefore(mark, pPr ? pPr.nextSibling : p.firstChild);
  });
  return copy;
}
