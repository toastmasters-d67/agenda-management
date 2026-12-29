import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import assert from 'node:assert/strict';
import { test } from 'node:test';
const { DOMParser, XMLSerializer } = createRequire(import.meta.url)('@xmldom/xmldom');
const source = await readFile(new URL('../lib/wordTemplateEdit.js', import.meta.url), 'utf8');
const E = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);

const r = (t, b) => `<w:r>${b ? '<w:rPr><w:b/></w:rPr>' : ''}<w:t>${t}</w:t></w:r>`;
const p = (...runs) => `<w:p>${runs.join('')}</w:p>`;
const row = (...cells) => `<w:tr>${cells.map((c) => `<w:tc>${c}</w:tc>`).join('')}</w:tr>`;
const load = (body) => new DOMParser().parseFromString(
  `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>${body}</w:body></w:document>`, 'text/xml');
const xml = (n) => new XMLSerializer().serializeToString(n);
const runs = (para) => Array.from(para.getElementsByTagName('w:t')).map((t) => t.textContent);

test('only the changed part of a paragraph changes, in its own run', () => {
  const cases = [
    ['Venue: {{地點}}', ['Venue:', ' {{地點}}']],
    ['Place: Taipei', ['Place:', ' Taipei']],
    ['Venue: Taipei 101', ['Venue:', ' Taipei 101']],
    ['{{地點}}', ['{{地點}}', '']],
    ['>Venue: Taipei', ['>Venue:', ' Taipei']],
    ['', ['', '']],
  ];
  for (const [value, want] of cases) {
    const [para] = E.editableParagraphs(load(p(r('Venue:', true), r(' Taipei'))));
    E.setParagraphText(para, value);
    assert.equal(E.paragraphText(para), value);
    assert.deepEqual(runs(para), want);
  }
});
test('repeated text and emoji survive any edit', () => {
  const words = ['aaa', 'aa', 'aaaa', 'a😀b', 'a😁b', '😀', '', 'aba'];
  for (const from of words) for (const to of words) {
    const [para] = E.editableParagraphs(load(p(r(from.slice(0, 1).replace(/[\uD800-\uDBFF]/, '')), r(/^[\uD800-\uDBFF]/.test(from) ? from : from.slice(1)))));
    E.setParagraphText(para, to);
    assert.equal(E.paragraphText(para), to);
    assert.ok(runs(para).every((t) => t.isWellFormed()));
  }
});
test('text put in an empty paragraph takes the paragraph mark look', () => {
  const [para] = E.editableParagraphs(load('<w:p><w:pPr><w:rPr><w:i/></w:rPr></w:pPr></w:p>'));
  E.setParagraphText(para, 'x');
  assert.match(xml(para), /<w:r><w:rPr><w:i\/><\/w:rPr><w:t[^>]*>x/);
});
test('a row can repeat, switch loop and stop; its inner conditions stay', () => {
  const doc = load(`<w:tbl>${row(p(r('5-7')), p(r('{{#專案}}P{{/專案}}')), p())}${row(p(r('b')), p())}</w:tbl>`);
  const tr = E.rowOf(E.editableParagraphs(doc)[0]);
  const loops = ['演講', '講評員'];
  const texts = () => E.editableParagraphs(doc).slice(0, 3).map(E.paragraphText);
  E.setRowLoop(tr, '演講', loops);
  assert.deepEqual(texts(), ['{{#演講}}5-7', '{{#專案}}P{{/專案}}', '{{/演講}}']);
  E.setRowLoop(tr, '講評員', loops);
  assert.equal(E.rowLoop(tr, loops), '講評員');
  assert.deepEqual(texts(), ['{{#講評員}}5-7', '{{#專案}}P{{/專案}}', '{{/講評員}}']);
  E.setRowLoop(tr, '', loops);
  assert.deepEqual(texts(), ['5-7', '{{#專案}}P{{/專案}}', '']);
  assert.equal(E.removeRow(tr), true);
  assert.equal(E.removeRow(E.rowOf(E.editableParagraphs(doc)[0])), false);
});
test('a paragraph Word requires is not removed', () => {
  const doc = load(`${p(r('a'))}<w:tbl>${row(p(r('b')) + p(r('c')), p(r('d')))}</w:tbl><w:p><w:pPr><w:sectPr/></w:pPr></w:p>`);
  const [a, b, c, d, s] = E.editableParagraphs(doc);
  assert.deepEqual([a, b, c, d, s].map(E.removeParagraph), [true, true, false, false, false]);
});
test('text boxes are left out; anchors number the same paragraphs in a copy', () => {
  const doc = load(`${p(r('a'), `<w:r><w:pict><w:txbxContent>${p(r('box'))}</w:txbxContent></w:pict></w:r>`)}${p(r('b'))}`);
  assert.deepEqual(E.editableParagraphs(doc).map(E.paragraphText), ['a', 'b']);
  const copy = E.withAnchors(doc, 'x-');
  assert.equal((xml(copy).match(/w:name="x-\d+"/g) || []).join(), 'w:name="x-0",w:name="x-1"');
  assert.doesNotMatch(xml(doc), /bookmarkStart/);
});
