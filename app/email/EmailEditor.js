'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { apiJson } from '@/lib/api';
import SendDialog from './SendDialog';
import { agendaName, agendasPath } from './shared';

// The draft editor: blocks on the left, the real email on the right.
const KINDS = {
  heading: ['標題', () => ({ text: '', level: 2 })],
  text: ['文字', () => ({ text: '' })],
  image: ['圖片', () => ({ url: '', alt: '', link: '' })],
  button: ['按鈕', () => ({ label: '', url: '' })],
  meeting: ['例會資訊', () => ({ title: '例會資訊', rows: [{ label: '日期', value: '' }, { label: '時間', value: '' }, { label: '地點', value: '' }] })],
  speakers: ['講者', () => ({ title: '本次講者', items: [{ name: '', title: '', note: '', photo: '' }] })],
  divider: ['分隔線', () => ({})],
};
const STYLES = [
  ['classic', '經典簡約'], ['spotlight', '活動聚焦'],
  ['journal', '暖調刊物'], ['gala', '藏青典禮'],
  ['cover', '大圖封面'], ['alternating', '圖文交錯'], ['cards', '講者卡片'],
];
// 各版型的預設主色，和 api/_mail.py 的 STYLE_COLORS 相同
const STYLE_COLOR = { alternating: '#103926', cards: '#22155e' };
const styleColor = (id) => STYLE_COLOR[id] || '#772432';
const STYLE_HINT = {
  cover: '第一張圖片、大標題與按鈕組成封面，下方顯示例會資訊。建議使用主體靠右的橫圖。',
  alternating: '圖片後接文字，中間可加小標題。圖文與講者會左右交錯，手機先顯示圖片。',
  cards: '首組講者會排在大標題下方，手機改為單欄。沒有照片時顯示姓名首字。',
};
const FIELDS = ['subject', 'preheader', 'blocks', 'design', 'audience', 'agendaId'];
const pickFields = (m) => Object.fromEntries(FIELDS.map((k) => [k, m[k]]));
let nextKey = 1;
const keyed = (m) => ({ ...pickFields(m), blocks: m.blocks.map((b) => ({ ...b, key: nextKey++ })) });
const plain = (d) => ({ ...d, blocks: d.blocks.map(({ key, ...b }) => b) });

export default function EmailEditor({ mail, clubId, guard, reload, onBack }) {
  const [draft, setDraft] = useState(() => keyed(mail));
  const [saved, setSaved] = useState(() => JSON.stringify(pickFields(mail)));
  const [active, setActive] = useState(null);
  const [drag, setDrag] = useState(null);
  const [preview, setPreview] = useState({ html: '', problems: [] });
  const [previewError, setPreviewError] = useState('');
  const [phone, setPhone] = useState(false);
  const previewRef = useRef(null);
  const style = draft.design.style || 'classic';
  const renderedStyle = useRef(null);
  const [msg, setMsg] = useState(['', '']);
  const [busy, setBusy] = useState(false);
  const [sending, setSending] = useState(false);
  const [agendas, setAgendas] = useState([]);
  const [list, setList] = useState(null);

  const body = plain(draft);
  const now = JSON.stringify(body);
  const dirty = now !== saved;
  const set = (patch) => { setDraft((d) => ({ ...d, ...patch })); setMsg(['', '']); };
  const setBlock = (key, patch) => set({ blocks: draft.blocks.map((b) => (b.key === key ? { ...b, ...patch } : b)) });

  useEffect(() => {
    guard.current = () => !dirty || confirm('有還沒儲存的修改，確定要離開嗎？');
    const warn = (e) => { if (dirty) e.preventDefault(); };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [dirty, guard]);
  useEffect(() => () => { guard.current = null; }, [guard]);

  useEffect(() => {
    apiJson(agendasPath(clubId)).then((r) => setAgendas(r.items), () => {});
    apiJson(`/email-contacts?club_id=${clubId}`).then(setList, () => {});
  }, [clubId]);

  // The server draws the preview, so what is shown is what is sent.
  useEffect(() => {
    let old = false;
    const t = setTimeout(async () => {
      const d = JSON.parse(now);
      try {
        const out = await apiJson('/emails/render', { method: 'POST', body: {
          club_id: Number(clubId), subject: d.subject, preheader: d.preheader, blocks: d.blocks, design: d.design } });
        if (!old) { renderedStyle.current = style; setPreview(out); setPreviewError(''); }
      } catch (e) { if (!old) setPreviewError(e.message); }
    }, renderedStyle.current === style ? 350 : 0);
    return () => { old = true; clearTimeout(t); };
  }, [now, clubId, style]);

  const save = useCallback(async () => {
    const d = JSON.parse(now);
    const { agendaId, ...rest } = d;
    await apiJson(`/emails/${mail.id}`, { method: 'PUT', body: { ...rest, agenda_id: agendaId } });
    setSaved(now);
  }, [now, mail.id]);

  async function run(fn, done) {
    setBusy(true);
    setMsg(['', '']);
    try { const text = await fn(); setMsg(['is-success', text || done]); return true; }
    catch (e) { setMsg(['is-error', e.message]); return false; }
    finally { setBusy(false); }
  }
  const test = () => run(async () => {
    if (dirty) await save();
    return `測試信已寄到 ${(await apiJson(`/emails/${mail.id}/test`, { method: 'POST', body: {} })).to}`;
  });
  async function send() {
    if (!dirty || await run(save, '已儲存')) setSending(true);
  }
  async function remove() {
    if (!confirm('確定要刪除這封草稿嗎？無法復原。')) return;
    if (await run(() => apiJson(`/emails/${mail.id}`, { method: 'DELETE' }).then(() => '已刪除'))) { guard.current = null; onBack(); }
  }

  // 主色還是版型預設值時，跟著換成新版型的預設色；自己選過的顏色不動
  function pickStyle(id) {
    if (id === style) return;
    const own = draft.design.color.toLowerCase() !== styleColor(style);
    set({ design: { ...draft.design, style: id, color: own ? draft.design.color : styleColor(id) } });
  }
  function add(type, at = draft.blocks.length) {
    const b = { type, ...KINDS[type][1](), key: nextKey++ };
    set({ blocks: draft.blocks.toSpliced(at, 0, b) });
    setActive(b.key);
  }
  function move(from, to) {
    if (to < 0 || to >= draft.blocks.length || from === to) return;
    const blocks = [...draft.blocks];
    blocks.splice(to, 0, ...blocks.splice(from, 1));
    set({ blocks });
  }
  async function fillMeeting(agendaId) {
    set({ agendaId: Number(agendaId) || null });
    if (!agendaId) return;
    await run(async () => {
      const got = await apiJson(`/emails/meeting-blocks?agenda_id=${agendaId}`);
      setDraft((d) => {
        const blocks = d.blocks.map((b) => (b.type === 'meeting' ? { ...b, rows: got.meeting.rows }
          : b.type === 'speakers' && got.speakers.items.length ? { ...b, items: got.speakers.items } : b));
        if (!blocks.some((b) => b.type === 'meeting')) blocks.push({ ...got.meeting, key: nextKey++ });
        return { ...d, blocks };
      });
    }, '已帶入例會資訊');
  }

  const a = draft.audience;
  const audience = (patch) => set({ audience: { ...a, ...patch } });

  return (
    <>
      <div className="email-head">
        <button className="btn-lifecycle" onClick={onBack}>← 所有信件</button>
        <span className={`form-msg ${msg[0]}`} role="status">{msg[1] || (dirty ? '有未儲存的修改' : '已儲存')}</span>
        <span className="email-spacer" />
        <button className="btn-lifecycle danger" onClick={remove} disabled={busy}>刪除</button>
        <button className="btn-lifecycle" onClick={test} disabled={busy}>寄測試信給我</button>
        <button className="btn-edit-row email-save" onClick={() => run(save, '已儲存')} disabled={busy || !dirty}>儲存</button>
        <button className="btn-add" onClick={send} disabled={busy}>寄出…</button>
      </div>

      <div className="email-layout">
        <div className="email-form">
          <section className="table-card email-box">
            <div className="modal-field"><label htmlFor="emSubject">主旨</label>
              <input id="emSubject" maxLength={200} value={draft.subject} onChange={(e) => set({ subject: e.target.value })} /></div>
            <div className="modal-field"><label htmlFor="emPre">預覽文字（收件匣裡接在主旨後面）</label>
              <input id="emPre" maxLength={200} value={draft.preheader} onChange={(e) => set({ preheader: e.target.value })} /></div>
            <div className="modal-field"><label htmlFor="emAgenda">綁定的例會</label>
              <select id="emAgenda" value={draft.agendaId || ''} onChange={(e) => fillMeeting(e.target.value)}>
                <option value="">不綁定</option>
                {agendas.map((g) => <option key={g.id} value={g.id}>{agendaName(g)}</option>)}
              </select>
              <div className="field-hint">選了就會更新信裡的例會資訊與講者。</div></div>
            <div className="email-design">
              <button className="btn-lifecycle email-jump" onClick={() => {
                previewRef.current.focus();
                previewRef.current.scrollIntoView({ block: 'start' });
              }}>選擇版型與預覽 ↓</button>
              <label>主色 <input type="color" value={draft.design.color} onChange={(e) => set({ design: { ...draft.design, color: e.target.value } })} /></label>
              <label><input type="checkbox" checked={draft.design.logo} onChange={(e) => set({ design: { ...draft.design, logo: e.target.checked } })} /> 顯示分會 Logo</label>
            </div>
          </section>

          <section className="table-card email-box">
            <h2 className="table-title">寄給誰</h2>
            <label className="email-check"><input type="checkbox" checked={a.members} onChange={(e) => audience({ members: e.target.checked })} />
              分會會員{list && <span className="mc-muted">{list.members.withEmail} 人有 Email（共 {list.members.total} 人）</span>}</label>
            <label className="email-check"><input type="checkbox" checked={a.contacts} onChange={(e) => audience({ contacts: e.target.checked })} />
              來賓名單{list && <span className="mc-muted">{list.contacts.length} 人</span>}</label>
            {a.contacts && list?.tags.length > 0 && (
              <div className="email-tags">
                <span className="field-hint">只寄給有這些標籤的來賓（不選就是全部）：</span>
                {list.tags.map((t) => (
                  <button key={t} type="button" aria-pressed={a.tags.includes(t)} className={a.tags.includes(t) ? 'on' : ''}
                          onClick={() => audience({ tags: a.tags.includes(t) ? a.tags.filter((x) => x !== t) : [...a.tags, t] })}>{t}</button>
                ))}
              </div>
            )}
          </section>

          <section aria-label="信件內容" className="email-blocks">
            {draft.blocks.map((b, i) => (
              <div key={b.key} className={`email-block${active === b.key ? ' on' : ''}${drag?.over === i ? ' over' : ''}`}
                   onDragOver={(e) => { if (drag) { e.preventDefault(); if (drag.over !== i) setDrag({ ...drag, over: i }); } }}
                   onDrop={(e) => { e.preventDefault(); if (drag) move(drag.from, i); setDrag(null); }}>
                <div className="email-block-bar">
                  <span className="email-grip" draggable title="拖曳排序" aria-hidden="true" onDragEnd={() => setDrag(null)}
                        onDragStart={(e) => { e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', ''); setDrag({ from: i, over: i }); }}>⠿</span>
                  <button className="email-block-name" aria-expanded={active === b.key} onClick={() => setActive(active === b.key ? null : b.key)}>
                    <b>{KINDS[b.type][0]}</b><span>{summary(b)}</span></button>
                  <button aria-label="上移" disabled={i === 0} onClick={() => move(i, i - 1)}>↑</button>
                  <button aria-label="下移" disabled={i === draft.blocks.length - 1} onClick={() => move(i, i + 1)}>↓</button>
                  <button aria-label="複製區塊" onClick={() => set({ blocks: draft.blocks.toSpliced(i + 1, 0, { ...structuredClone(b), key: nextKey++ }) })}>⧉</button>
                  <button aria-label="刪除區塊" onClick={() => set({ blocks: draft.blocks.filter((x) => x.key !== b.key) })}>✕</button>
                </div>
                {active === b.key && b.type !== 'divider' && <BlockForm b={b} clubId={clubId} onChange={(patch) => setBlock(b.key, patch)} />}
              </div>
            ))}
            <div className="email-add">
              <span>加入：</span>
              {Object.entries(KINDS).map(([type, [name]]) => (
                <button key={type} onClick={() => { const at = draft.blocks.findIndex((x) => x.key === active); add(type, at < 0 ? undefined : at + 1); }}>{name}</button>
              ))}
            </div>
          </section>
        </div>

        <div className="email-preview" ref={previewRef} tabIndex={-1}>
          <div className="email-preview-bar">
            <span className="table-title">版型與預覽</span>
            <div className="email-seg">
              <button aria-pressed={!phone} className={phone ? '' : 'on'} onClick={() => setPhone(false)}>電腦</button>
              <button aria-pressed={phone} className={phone ? 'on' : ''} onClick={() => setPhone(true)}>手機</button>
            </div>
          </div>
          <div className="email-styles" role="group" aria-label="信件版型" style={{ '--brand': draft.design.color }}>
            {STYLES.map(([id, label]) => (
              <button key={id} type="button" aria-pressed={style === id} data-style={id}
                onClick={() => pickStyle(id)}>
                <span className="email-mini" aria-hidden="true"><i /><i /><i /></span>
                {label}
              </button>
            ))}
          </div>
          {STYLE_HINT[style] && <div className="email-style-hint" role="status">{STYLE_HINT[style]}</div>}
          {previewError && <div className="form-msg is-error" role="alert">{previewError}</div>}
          <div className="email-inbox"><b>{draft.subject || '（沒有主旨）'}</b> {draft.preheader}</div>
          <iframe title="信件預覽" sandbox="" srcDoc={preview.html} className={phone ? 'phone' : ''} />
          {preview.problems.length > 0 && <ul className="email-problems">{preview.problems.map((p) => <li key={p}>{p}</li>)}</ul>}
        </div>
      </div>
      {sending && <SendDialog mail={mail} onClose={() => setSending(false)} onSent={() => { guard.current = null; reload(); }} />}
    </>
  );
}

function summary(b) {
  const text = { heading: b.text, text: b.text, image: b.alt || (b.url ? '' : '還沒選圖片'), button: b.label,
    meeting: b.rows?.map((r) => r.value).filter(Boolean).join('、'), speakers: b.items?.map((i) => i.name).filter(Boolean).join('、') }[b.type];
  return (text || '').slice(0, 60);
}

function BlockForm({ b, clubId, onChange }) {
  const input = (key, label, props = {}) => (
    <div className="modal-field"><label>{label}<input value={b[key]} onChange={(e) => onChange({ [key]: e.target.value })} {...props} /></label></div>
  );
  const rows = (key, blank, render) => (
    <>
      {input('title', '標題', { maxLength: 100 })}
      {b[key].map((r, i) => (
        <div className="email-row" key={i}>
          {render(r, (patch) => onChange({ [key]: b[key].map((x, j) => (j === i ? { ...x, ...patch } : x)) }))}
          <button className="btn-del-row" aria-label="移除這一項" onClick={() => onChange({ [key]: b[key].filter((_, j) => j !== i) })}>✕</button>
        </div>
      ))}
      {b[key].length < 12 && <button className="badge-link" onClick={() => onChange({ [key]: [...b[key], blank] })}>再加一項</button>}
    </>
  );
  return (
    <div className="email-block-form">
      {b.type === 'heading' && <>{input('text', '文字', { maxLength: 200 })}
        <div className="modal-field"><label>大小<select value={b.level} onChange={(e) => onChange({ level: Number(e.target.value) })}>
          <option value={1}>大標題</option><option value={2}>小標題</option></select></label></div></>}
      {b.type === 'text' && <TextField value={b.text} onChange={(text) => onChange({ text })} />}
      {b.type === 'image' && <>
        <ImagePick url={b.url} clubId={clubId} onPick={(url) => onChange({ url })} />
        {input('alt', '圖片說明（圖片沒顯示時會看到）', { maxLength: 200 })}{input('link', '點圖片開啟的網址（選填）', { type: 'url', placeholder: 'https://' })}</>}
      {b.type === 'button' && <>{input('label', '按鈕文字', { maxLength: 60 })}{input('url', '連結', { type: 'url', placeholder: 'https://' })}</>}
      {b.type === 'meeting' && rows('rows', { label: '', value: '' }, (r, edit) => <>
        <input className="email-row-label" aria-label="欄位名稱" value={r.label} maxLength={20} onChange={(e) => edit({ label: e.target.value })} />
        <input aria-label="內容" value={r.value} maxLength={300} onChange={(e) => edit({ value: e.target.value })} /></>)}
      {b.type === 'speakers' && rows('items', { name: '', title: '', note: '', photo: '' }, (r, edit) => (
        <div className="email-speaker">
          <ImagePick small url={r.photo} clubId={clubId} onPick={(photo) => edit({ photo })} />
          <div>
            <input aria-label="姓名" placeholder="姓名" value={r.name} maxLength={100} onChange={(e) => edit({ name: e.target.value })} />
            <input aria-label="講題" placeholder="講題" value={r.title} maxLength={200} onChange={(e) => edit({ title: e.target.value })} />
            <input aria-label="介紹" placeholder="介紹（選填）" value={r.note} maxLength={500} onChange={(e) => edit({ note: e.target.value })} />
          </div>
        </div>))}
    </div>
  );
}

function TextField({ value, onChange }) {
  const ref = useRef(null);
  // Wraps the selection (or a sample word) and keeps it selected.
  function wrap(before, after, sample) {
    const el = ref.current;
    const [from, to] = [el.selectionStart, el.selectionEnd];
    const word = value.slice(from, to) || sample;
    onChange(value.slice(0, from) + before + word + after + value.slice(to));
    requestAnimationFrame(() => { el.focus(); el.setSelectionRange(from + before.length, from + before.length + word.length); });
  }
  function link() {
    const url = prompt('連結網址', 'https://');
    if (url && url !== 'https://') wrap('[', `](${url.trim()})`, '連結文字');
  }
  return (
    <div className="modal-field">
      <div className="email-tools">
        <button type="button" onClick={() => wrap('**', '**', '粗體')}><b>粗體</b></button>
        <button type="button" onClick={link}>連結</button>
        <button type="button" onClick={() => wrap('- ', '', '項目')}>清單</button>
        <button type="button" onClick={() => wrap('', '{{姓名}}', '')}>收件人姓名</button>
      </div>
      <textarea ref={ref} aria-label="文字內容" rows={8} maxLength={5000} value={value} onChange={(e) => onChange(e.target.value)} />
      <div className="field-hint">空一行就是新段落。{'{{姓名}}'} 寄出時會換成每個人的名字。</div>
    </div>
  );
}

// Outlook cannot crop, so a speaker's photo is cut to a square before it is uploaded.
async function squarePhoto(file) {
  const img = await createImageBitmap(file).catch(() => { throw new Error('這張圖片打不開，請換一張'); });
  const side = Math.min(img.width, img.height);
  const pixels = Math.min(536, side);  // 信裡最大顯示 268px，留兩倍給高解析度螢幕
  const canvas = Object.assign(document.createElement('canvas'), { width: pixels, height: pixels });
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#fff';  // JPEG 沒有透明
  ctx.fillRect(0, 0, pixels, pixels);
  ctx.drawImage(img, (img.width - side) / 2, (img.height - side) / 2, side, side, 0, 0, pixels, pixels);
  const blob = await new Promise((done) => canvas.toBlob(done, 'image/jpeg', 0.85));
  return new File([blob], 'speaker.jpg', { type: 'image/jpeg' });
}

function ImagePick({ url, clubId, onPick, small = false }) {
  const [state, setState] = useState('');
  async function upload(e) {
    let file = e.target.files[0];
    e.target.value = '';
    if (!file) return;
    if (!/^image\/(jpeg|png|gif)$/.test(file.type)) { setState('請用 JPG、PNG 或 GIF，其他格式有些信箱看不到'); return; }
    if (file.size > 3 * 1024 * 1024) { setState('圖片請小於 3 MB，收件人才開得快'); return; }
    setState('上傳中…');
    try {
      if (small) file = await squarePhoto(file);
      const { uploadUrl, publicUrl } = await apiJson('/upload/presign', { method: 'POST', body: { filename: file.name, content_type: file.type, club_id: Number(clubId) } });
      const res = await fetch(uploadUrl, { method: 'PUT', headers: { 'Content-Type': file.type }, body: file });
      if (!res.ok) throw new Error('上傳失敗，請再試一次');
      onPick(publicUrl);
      setState('');
    } catch (err) { setState(err.message); }
  }
  return (
    <div className={`email-image${small ? ' small' : ''}`}>
      {url && <img src={url} alt="" />}
      <label className="btn-lifecycle">{url ? '換圖' : small ? '照片' : '選擇圖片'}<input type="file" accept="image/jpeg,image/png,image/gif" onChange={upload} /></label>
      {url && <button type="button" className="badge-link" onClick={() => onPick('')}>移除</button>}
      <span className="field-hint" role="status">{state}</span>
    </div>
  );
}
