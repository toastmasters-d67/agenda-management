'use client';

import { useEffect, useState } from 'react';
import { apiFetch, apiJson } from '@/lib/api';
import { withBase } from '@/lib/basePath';
import { AGENDA_TEMPLATES, TEMPLATE_OPTIONS } from '@/lib/agendaTemplates';
import { clubTemplates } from '@/lib/clubTemplates';
import {
  WORD_DEFAULT_TEMPLATE, WORD_FIELDS, WORD_LOOPS, WORD_PICTURES, checkWordTemplate,
} from '@/lib/wordExport';
import WordTemplateEditor from './WordTemplateEditor';
import './agenda-templates-dialog.css';

// 議程管理 › 議程版型: a club's agenda templates in one place — its default one
// and any number of named extra ones (lib/clubTemplates.js). Everything here is
// a draft until 儲存: files are checked when chosen and uploaded on save.

const DOCX_TYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
let draftKey = 0;

const toDraft = (t) => ({ ...t, key: `k${draftKey++}`, files: {}, notes: {} });

async function uploadWord(file, clubId) {
  const { uploadUrl, publicUrl } = await apiJson('/upload/presign', {
    method: 'POST',
    // Some systems hand over a .docx with no MIME type.
    body: { filename: file.name, content_type: DOCX_TYPE, club_id: clubId },
  });
  const res = await fetch(uploadUrl, { method: 'PUT', headers: { 'Content-Type': DOCX_TYPE }, body: file });
  if (!res.ok) throw new Error(`「${file.name}」上傳至雲端失敗`);
  return publicUrl;
}

export default function AgendaTemplatesDialog({ clubId, onClose }) {
  const [club, setClub] = useState(null);
  const [items, setItems] = useState([]);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [editing, setEditing] = useState(null);   // { key, slot, source, fileName } in the online editor

  useEffect(() => {
    let gone = false;
    apiJson('/clubs').then((clubs) => {
      if (gone) return;
      const c = clubs.find((x) => x.id === clubId);
      if (!c) { setError('找不到分會'); return; }
      setClub(c);
      setItems(clubTemplates(c).map(toDraft));
    }).catch((e) => { if (!gone) setError(e.message || '載入失敗'); });
    return () => { gone = true; };
  }, [clubId]);

  const patch = (key, change) => {
    setDirty(true);
    setItems((list) => list.map((t) => (t.key === key ? { ...t, ...change(t) } : t)));
  };

  const add = () => {
    setDirty(true);
    setItems((list) => [...list, toDraft({ id: null, name: '', template_key: list[0].template_key, word_template_url: null })]);
  };

  const remove = (t) => {
    if ((t.id || t.name.trim())
        && !confirm(`刪除版型「${t.name.trim() || '未命名'}」？使用它的議程會改用預設版型，Word 範本檔案也會在儲存時刪除。`)) return;
    setDirty(true);
    setItems((list) => list.filter((x) => x.key !== t.key));
  };

  // Check a chosen .docx before staging it: a broken template is refused,
  // unknown marks (they'd print blank) and a file without marks only warn.
  // Resolves to what is wrong with the file, or '' when it was staged.
  const stageWord = async (key, slot, file) => {
    const { errors, unknown, marks } = await checkWordTemplate(await file.arrayBuffer(), club);
    if (errors.length) return errors.join('；');
    let note = { kind: 'ok', text: '範本檢查通過' };
    if (!marks) {
      note = { kind: 'warn', text: '這份檔案沒有任何 {{標記}}：每一場都會印出一模一樣的內容，不會帶入議程表單填的資料。請按「線上編輯」，把日期、主題、人名等每場不同的地方換成欄位。' };
    } else if (unknown.length) {
      note = { kind: 'warn', text: `這些標記系統不認得，下載時會是空白：${unknown.map((u) => `{{${u}}}`).join('、')}` };
    }
    patch(key, (x) => ({ files: { ...x.files, [slot]: file }, notes: { ...x.notes, [slot]: note } }));
    return '';
  };

  const chooseWord = async (t, slot, input) => {
    const file = input.files[0];
    input.value = '';
    if (!file) return;
    const problem = await stageWord(t.key, slot, file);
    if (problem) {
      patch(t.key, (x) => ({ notes: { ...x.notes, [slot]: { kind: 'err', text: `「${file.name}」有錯，請修正後再上傳：${problem}` } } }));
    }
  };

  // The online editor opens the staged file, else the uploaded one.
  const openEditor = async (t, slot) => {
    setError('');
    try {
      const file = t.files[slot];
      let source;
      if (file) source = await file.arrayBuffer();
      else {
        const res = await apiFetch(`/image-proxy?url=${encodeURIComponent(t[slot])}`);
        if (!res.ok) throw new Error('Word 範本下載失敗');
        source = await res.arrayBuffer();
      }
      setEditing({ key: t.key, slot, source, fileName: file ? file.name : `${t.name.trim() || '議程範本'}.docx` });
    } catch (e) {
      setError(e.message || 'Word 範本開啟失敗');
    }
  };

  const clearWord = (t, slot) => patch(t.key, (x) => ({
    [slot]: null, files: { ...x.files, [slot]: null }, notes: { ...x.notes, [slot]: null },
  }));

  const close = () => {
    if (saving || (dirty && !confirm('尚未儲存的變更會遺失，確定關閉？'))) return;
    onClose();
  };

  const save = async () => {
    const names = items.map((t) => t.name.trim());
    if (names.some((n) => !n)) { setError('請填入每個版型的名稱'); return; }
    const dup = names.find((n, i) => names.indexOf(n) !== i);
    if (dup) { setError(`版型名稱「${dup}」重複了`); return; }
    setSaving(true);
    setError('');
    try {
      const out = [];
      for (const t of items) {
        const row = {
          id: t.id || null, name: t.name.trim(), template_key: t.template_key,
          word_template_url: t.word_template_url || null, word_template_url_en: t.word_template_url_en || null,
        };
        for (const [slot, file] of Object.entries(t.files)) {
          if (file) row[slot] = await uploadWord(file, clubId);
        }
        out.push(row);
      }
      const [first, ...rest] = out;
      await apiJson(`/clubs/${clubId}/agenda-templates`, { method: 'PUT', body: { default: first, templates: rest } });
      onClose();
    } catch (e) {
      setError(e.message || '儲存失敗');
      setSaving(false);
    }
  };

  const wordSlot = (t, slot, label) => {
    const file = t.files[slot];
    const note = t.notes[slot];
    return (
      <div className="at-word" key={slot}>
        <div className="at-word-label">{label}</div>
        <div className="at-word-row">
          <span className="at-word-status">
            {file ? `已選擇「${file.name}」，儲存時上傳`
              : t[slot] ? <a href={t[slot]} download target="_blank" rel="noopener">下載目前範本</a>
                : '未上傳（使用網頁版型）'}
          </span>
          <label className="at-btn">
            {t[slot] || file ? '更換' : '上傳'}
            <input type="file" accept={`.docx,${DOCX_TYPE}`} onChange={(e) => chooseWord(t, slot, e.target)} />
          </label>
          {(t[slot] || file) && <button type="button" className="at-btn at-btn-main" onClick={() => openEditor(t, slot)}>線上編輯</button>}
          {(t[slot] || file) && <button type="button" className="at-btn" onClick={() => clearWord(t, slot)}>移除</button>}
        </div>
        {note && <div className={`at-note at-note-${note.kind}`}>{note.text}</div>}
      </div>
    );
  };

  return (
    <div className="at-overlay">
      {editing && (
        <WordTemplateEditor source={editing.source} fileName={editing.fileName} club={club}
                            onClose={() => setEditing(null)}
                            onDone={async (file) => {
                              const problem = await stageWord(editing.key, editing.slot, file);
                              if (!problem) setEditing(null);
                              return problem;
                            }} />
      )}
      <div className="at-dialog" role="dialog" aria-modal="true" aria-labelledby="atTitle">
        <div className="at-head">
          <h3 id="atTitle">議程版型{club ? `：${club.name}` : ''}</h3>
          <button type="button" className="at-close" onClick={close} aria-label="關閉">✕</button>
        </div>

        <div className="at-body">
          <p className="at-hint">
            可以替不同的例會（一般例會、特別活動、演講比賽…）各準備一個版型，編輯議程時用「議程版型」選單切換。
            上傳分會自己的 Word 議程後，按「線上編輯」設定哪些內容每場帶入、哪些固定。有 Word 範本的版型，預覽、PDF、JPG、Word 都照範本排；沒有上傳就用選的網頁版型。
          </p>
          {!club && !error && <p className="at-hint">載入中…</p>}

          {items.map((t, i) => {
            const fixedLang = (AGENDA_TEMPLATES[t.template_key] || AGENDA_TEMPLATES.standard).langToggle === false;
            return (
              <section className="at-card" key={t.key}>
                <div className="at-card-head">
                  <span className={`at-tag ${i === 0 ? 'at-tag-default' : ''}`}>{i === 0 ? '預設' : `版型 ${i + 1}`}</span>
                  {i > 0 && <button type="button" className="at-btn at-btn-del" onClick={() => remove(t)}>刪除</button>}
                </div>
                <div className="at-grid">
                  <label className="at-field">
                    <span>名稱</span>
                    <input type="text" maxLength={40} value={t.name} placeholder="例如 演講比賽"
                           onChange={(e) => { const name = e.target.value; patch(t.key, () => ({ name })); }} />
                  </label>
                  <label className="at-field">
                    <span>網頁版型（也決定編輯時有哪些欄位）</span>
                    <select value={t.template_key}
                            onChange={(e) => { const v = e.target.value; patch(t.key, () => ({ template_key: v })); }}>
                      {TEMPLATE_OPTIONS.map((o) => <option key={o.key} value={o.key}>{o.label}</option>)}
                    </select>
                  </label>
                </div>
                {i === 0 ? (
                  <>
                    {wordSlot(t, 'word_template_url', '中文場 Word 範本（.docx）')}
                    {wordSlot(t, 'word_template_url_en', '英文場 Word 範本（.docx）')}
                    <p className="at-hint">{fixedLang
                      ? '這個網頁版型沒有中英切換，兩格只要上傳一份就會套用。'
                      : '議程依自己的語言（編輯頁「設定 › 語言」）使用對應的那一份；只上傳一份時，另一種語言的議程維持網頁版型。'}</p>
                  </>
                ) : wordSlot(t, 'word_template_url', 'Word 範本（.docx，中英文場都用這一份）')}
              </section>
            );
          })}

          {club && (
            <>
              <button type="button" className="at-add" onClick={add}>＋ 新增版型</button>
              <p className="at-hint">
                <a href={WORD_DEFAULT_TEMPLATE} download="議程預設範本.docx">下載預設 Word 範本</a>
                　·　顏色、幹部、QR code 等版面內容在
                <a href={withBase(`/club?template=${clubId}`)}>分會管理 › 版型設定</a>
              </p>
              <WordHelp />
            </>
          )}
        </div>

        {error && <div className="at-error" role="alert">{error}</div>}
        <div className="at-actions">
          <button type="button" className="at-cancel" onClick={close}>取消</button>
          <button type="button" className="at-save" onClick={save} disabled={!club || saving}>{saving ? '儲存中…' : '儲存'}</button>
        </div>
      </div>
    </div>
  );
}

// Reference of the marks a template may use, from lib/wordExport.js.
function WordHelp() {
  const list = (rows) => (
    <ul>{rows.map(([k, d]) => <li key={k}><code>{`{{${k}}}`}</code>{d ? ` ${d}` : ''}</li>)}</ul>
  );
  return (
    <details className="at-help">
      <summary>可用的標記（點開查看）</summary>
      <p>在 Word 裡輸入 <code>{'{{標記}}'}</code>，下載時會換成當次例會的資料，其他文字每場都一樣。重複的項目（演講、講評員…）把開頭
        <code>{'{{#演講}}'}</code> 與結尾 <code>{'{{/演講}}'}</code> 放在表格的同一列，該列會依人數重複。建議從「下載預設 Word 範本」開始改。</p>
      {Object.entries(WORD_FIELDS).map(([g, rows]) => <div className="at-help-group" key={g}><strong>{g}</strong>{list(rows)}</div>)}
      {Object.entries(WORD_LOOPS).map(([name, { desc, fields }]) => (
        <div className="at-help-group" key={name}><strong>{`{{#${name}}} … {{/${name}}}`}</strong>：{desc}{list(fields)}</div>
      ))}
      <div className="at-help-group"><strong>圖片</strong>：在 Word 放一張佔位圖片，替代文字設為標記，下載時換成當次的圖片（裁成佔位圖的大小）{list(WORD_PICTURES)}</div>
      <div className="at-help-group"><strong>填滿頁面</strong>：議程表格的「替代文字 → 標題」設為 <code>{'{{填滿:150}}'}</code>（單位 mm），
        下載時會依這場的列數把表格拉高到這個高度，演講多寡都填滿 A4；已經夠高的場次不會再拉長。數字請量「頁面剩下多少可以給表格」再減一點緩衝。</div>
    </details>
  );
}
