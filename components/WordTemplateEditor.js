'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { WORD_FIELDS, WORD_LOOPS } from '@/lib/wordExport';
import { clubCustomRoles } from '@/lib/meetingRoles';
import { matchWordLayout, parseForPreview } from '@/lib/docxPreviewFix';
import {
  canLoop, editableParagraphs, paragraphText, removeParagraph, removeRow, rowLoop, rowOf,
  setParagraphText, setRowLoop, withAnchors,
} from '@/lib/wordTemplateEdit';
import './word-template-editor.css';

// Online editor for a Word template: the file is drawn on the left; clicking a
// text shows it on the right, where all or part of it can be swapped for a
// {{mark}} filled in per meeting. Whatever isn't a mark prints the same every
// time. Only word/document.xml changes, so the file's design stays as it was.

const DOC = 'word/document.xml';
const ANCHOR = 'wte-p-';
const LOOPS = Object.keys(WORD_LOOPS);
const DOCX_TYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';

function toXml(doc) {
  const xml = new XMLSerializer().serializeToString(doc);
  return xml.startsWith('<?xml') ? xml : `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n${xml}`;
}
const toDoc = (xml) => {
  const doc = new DOMParser().parseFromString(xml, 'application/xml');
  if (doc.getElementsByTagName('parsererror').length) throw new Error('Word 內容無法解析');
  return doc;
};

/**
 * `source`: the .docx as an ArrayBuffer. `onDone(file)` gets the edited File
 * and resolves to an error message, or '' when it was accepted.
 */
export default function WordTemplateEditor({ source, fileName, club, onDone, onClose }) {
  const zip = useRef(null);
  const doc = useRef(null);
  const history = useRef([]);            // earlier document.xml, newest last
  const lastEdit = useRef('');           // typing in one paragraph is one undo step
  const host = useRef(null);
  const input = useRef(null);
  const [version, setVersion] = useState(0);       // bumped on every change → redraw
  const [sel, setSel] = useState(null);            // selected paragraph's index
  const [query, setQuery] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(true);

  useEffect(() => {
    let gone = false;
    (async () => {
      try {
        const { default: PizZip } = await import('pizzip');
        const z = new PizZip(source);
        const d = toDoc(z.file(DOC).asText());
        if (gone) return;
        zip.current = z;
        doc.current = d;
        setVersion(1);
      } catch (e) {
        if (!gone) { setError(`無法開啟這份 Word：${e.message || e}`); setBusy(false); }
      }
    })();
    return () => { gone = true; };
  }, [source]);

  // Draw the document, a moment after the last change.
  useEffect(() => {
    if (!version) return undefined;
    let gone = false;
    const timer = setTimeout(async () => {
      try {
        const [{ default: PizZip }, { parseAsync, renderDocument }] = await Promise.all([import('pizzip'), import('docx-preview')]);
        const copy = new PizZip(source);
        copy.file(DOC, toXml(withAnchors(doc.current, ANCHOR)));
        const options = { inWrapper: true, breakPages: true, ignoreLastRenderedPageBreak: true, experimental: true, useBase64URL: true };
        const nodes = await renderDocument(await parseForPreview(parseAsync, copy.generate({ type: 'blob' }), options), options);
        if (gone || !host.current) return;
        host.current.replaceChildren(...nodes);
        matchWordLayout(host.current);
        const paras = editableParagraphs(doc.current);
        host.current.querySelectorAll(`[id^="${ANCHOR}"]`).forEach((a) => {
          const el = a.closest('p');
          if (!el) return;
          const i = Number(a.id.slice(ANCHOR.length));
          el.dataset.para = i;
          if (paras[i] && paragraphText(paras[i]).includes('{{')) el.classList.add('wte-marked');
        });
        showSelected(selRef.current);
        setBusy(false);
      } catch (e) {
        if (!gone) { setError(`預覽失敗：${e.message || e}`); setBusy(false); }
      }
    }, version === 1 ? 0 : 250);
    return () => { gone = true; clearTimeout(timer); };
  }, [version, source]);

  const selRef = useRef(null);
  const showSelected = (i) => {
    host.current?.querySelectorAll('.wte-selected').forEach((el) => el.classList.remove('wte-selected'));
    const el = i == null ? null : host.current?.querySelector(`[data-para="${i}"]`);
    el?.classList.add('wte-selected');
    return el;
  };
  const select = (i, scroll = false) => {
    selRef.current = i;
    lastEdit.current = '';
    setSel(i);
    setError('');
    const el = showSelected(i);
    if (scroll) el?.scrollIntoView({ block: 'center' });
  };
  // A freshly selected text is highlighted whole: picking a mark replaces all
  // of it, unless a part is highlighted first.
  useEffect(() => {
    if (sel != null) { input.current?.focus({ preventScroll: true }); input.current?.select(); }
  }, [sel]);

  const paras = version ? editableParagraphs(doc.current) : [];
  const para = sel == null ? null : paras[sel] || null;
  const text = para ? paragraphText(para) : '';
  const row = para ? rowOf(para) : null;
  const loop = row ? rowLoop(row, LOOPS) : '';

  /** Run a change to the document as one undo step (or part of the last, for typing). */
  const edit = (change, key = '') => {
    const before = toXml(doc.current);
    if (change() === false) return false;
    if (!key || key !== lastEdit.current) history.current.push(before);
    if (history.current.length > 100) history.current.shift();
    lastEdit.current = key;
    setError('');
    setVersion((v) => v + 1);
    return true;
  };
  const undo = () => {
    const xml = history.current.pop();
    if (!xml) return;
    doc.current = toDoc(xml);
    lastEdit.current = '';
    if (selRef.current >= editableParagraphs(doc.current).length) select(null);
    setVersion((v) => v + 1);
  };

  const insertMark = (name) => {
    const el = input.current;
    const from = el ? el.selectionStart : 0;
    const to = el ? el.selectionEnd : text.length;
    const mark = `{{${name}}}`;
    edit(() => setParagraphText(para, text.slice(0, from) + mark + text.slice(to)));
    requestAnimationFrame(() => { el?.focus({ preventScroll: true }); el?.setSelectionRange(from + mark.length, from + mark.length); });
  };
  const dropRow = () => {
    if (edit(() => removeRow(row))) select(null);
    else setError('這是表格唯一的一列，不能刪除');
  };
  const dropParagraph = () => {
    if (edit(() => removeParagraph(para))) select(null);
    else setError('這一格只剩這一段，不能刪除；可以把文字清空');
  };
  const nextWithText = (step) => {
    for (let i = (sel ?? (step > 0 ? -1 : paras.length)) + step; i >= 0 && i < paras.length; i += step) {
      if (paragraphText(paras[i]).trim()) { select(i, true); return; }
    }
  };

  const groups = useMemo(() => {
    const customs = clubCustomRoles(club).map((r) => [r.zh, '']);
    return [
      ...(loop ? [[`這一列（${loop}）的欄位`, WORD_LOOPS[loop].fields]] : []),
      ...Object.entries(WORD_FIELDS),
      ...(customs.length ? [['分會自訂角色', customs]] : []),
    ];
  }, [club, loop]);
  const q = query.trim().toLowerCase();
  const shown = groups
    .map(([g, rows]) => [g, rows.filter(([k, d]) => !q || `${k} ${d} ${g}`.toLowerCase().includes(q))])
    .filter(([, rows]) => rows.length);

  const close = () => {
    if (history.current.length && !confirm('這次的編輯還沒套用，確定關閉？')) return;
    onClose();
  };
  const done = async () => {
    setBusy(true);
    const { default: PizZip } = await import('pizzip');
    const out = new PizZip(source);
    out.file(DOC, toXml(doc.current));
    const blob = out.generate({ type: 'blob', mimeType: DOCX_TYPE, compression: 'DEFLATE' });
    const problem = await onDone(new File([blob], fileName, { type: DOCX_TYPE }));
    if (problem) { setError(problem); setBusy(false); }
  };

  return (
    <div className="wte" role="dialog" aria-modal="true" aria-labelledby="wteTitle">
      <div className="wte-bar">
        <h3 id="wteTitle">編輯範本：{fileName}</h3>
        <span className="wte-legend"><i /> 每場帶入　其餘文字每場固定</span>
        <button type="button" className="at-btn" onClick={undo} disabled={!history.current.length}>復原</button>
        <button type="button" className="at-cancel" onClick={close}>取消</button>
        <button type="button" className="at-save" onClick={done} disabled={busy || !version}>完成編輯</button>
      </div>
      <div className="wte-main">
        <div className="wte-preview" onClick={(e) => {
          if (e.target.closest('a')) e.preventDefault();
          const el = e.target.closest('[data-para]') || e.target.closest('td')?.querySelector('[data-para]');
          if (el) select(Number(el.dataset.para));
        }}>
          {busy && <div className="wte-busy">處理中…</div>}
          <div ref={host} className="wte-doc" />
        </div>

        <aside className="wte-panel">
          {error && <div className="wte-error" role="alert">{error}</div>}
          <div className="wte-nav">
            <button type="button" className="at-btn" onClick={() => nextWithText(-1)}>↑ 上一段</button>
            <button type="button" className="at-btn" onClick={() => nextWithText(1)}>↓ 下一段</button>
          </div>
          {!para ? (
            <div className="wte-help">
              <p>點左邊的文字開始編輯：</p>
              <ol>
                <li>每場不同的內容（日期、主題、人名…），從欄位清單選一個換上去。</li>
                <li>每場都一樣的文字不用動。</li>
                <li>演講、講評員這種人數會變的列：只留一列，把它設成「依人數重複」，其他列刪掉。</li>
              </ol>
              <p>圖片和文字方塊裡的字不能在這裡改，請在 Word 裡修改後重新上傳。</p>
            </div>
          ) : (
            <>
              <label className="at-field">
                <span>這一段的文字（可直接修改）</span>
                <textarea ref={input} rows={3} value={text}
                          onChange={(e) => { const v = e.target.value.replace(/\r?\n/g, ' '); edit(() => setParagraphText(para, v), `text${sel}`); }} />
              </label>
              <div className="wte-actions">
                <button type="button" className="at-btn at-btn-del" onClick={dropParagraph}>刪除這一段</button>
                {row && <button type="button" className="at-btn at-btn-del" onClick={dropRow}>刪除整列</button>}
              </div>
              {row && (canLoop(row) || loop) && (
                <label className="at-field">
                  <span>這一列依人數重複</span>
                  <select value={loop} onChange={(e) => { const v = e.target.value; edit(() => setRowLoop(row, v, LOOPS)); }}>
                    <option value="">不重複</option>
                    {LOOPS.map((n) => <option key={n} value={n}>{n}：{WORD_LOOPS[n].desc}</option>)}
                  </select>
                  {!loop && <small className="wte-tip">講題、講者、講評員姓名等欄位，要先在這裡選擇重複的項目才會出現在下面。</small>}
                </label>
              )}
              <label className="at-field">
                <span>換成每場帶入的欄位（取代上面反白的文字）</span>
                <input type="search" value={query} placeholder="搜尋欄位，例如 日期、計時員" onChange={(e) => setQuery(e.target.value)} />
              </label>
              <div className="wte-marks">
                {shown.map(([g, rows]) => (
                  <div key={g}>
                    <div className="wte-group">{g}</div>
                    {rows.map(([k, d]) => (
                      <button type="button" key={k} title={d} onMouseDown={(e) => e.preventDefault()} onClick={() => insertMark(k)}>
                        {k}{d && <small>{d}</small>}
                      </button>
                    ))}
                  </div>
                ))}
                {!shown.length && <p>找不到「{query}」</p>}
              </div>
            </>
          )}
        </aside>
      </div>
    </div>
  );
}
