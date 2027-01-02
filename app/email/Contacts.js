'use client';

import { useCallback, useEffect, useState } from 'react';
import { apiJson } from '@/lib/api';
import { withBase } from '@/lib/basePath';
import { parseContacts } from '@/lib/emailContacts';

// The mailing list. Members come from 會員管理; this is where guests are kept.
export default function Contacts({ clubId }) {
  const [data, setData] = useState(null);
  const [filter, setFilter] = useState('');
  const [editing, setEditing] = useState(null);      // null | {} new people | a contact
  const [msg, setMsg] = useState(['', '']);
  const load = useCallback(() => apiJson(`/email-contacts?club_id=${clubId}`).then(setData, (e) => setMsg(['is-error', e.message])), [clubId]);
  useEffect(() => { load(); }, [load]);
  if (!data) return msg[1] ? <div className="table-empty" role="alert">{msg[1]}</div> : <div className="loading-spinner"><div className="spinner" /></div>;

  const q = filter.trim().toLowerCase();
  const shown = data.contacts.filter((c) => !q || `${c.name} ${c.email} ${c.tags.join(' ')}`.toLowerCase().includes(q));
  const m = data.members;

  async function remove(c) {
    if (!confirm(`從名單刪除 ${c.name || c.email}？`)) return;
    try { await apiJson(`/email-contacts/${c.id}`, { method: 'DELETE' }); setMsg(['is-success', '已刪除']); } catch (e) { setMsg(['is-error', e.message]); }
    load();
  }

  return (
    <>
      <div className="email-notice plain">
        會員不用加進來：{m.total} 位會員中有 {m.withEmail} 位填了 Email，寄信時會自動帶入{m.unsubscribed > 0 && `（${m.unsubscribed} 位已退訂）`}。
        {m.withEmail < m.total && <a href={withBase('/member')}>到會員管理補 Email</a>}
      </div>
      <div className="table-card">
        <div className="table-header">
          <div className="table-header-left"><span className="table-title">來賓名單</span><span className="badge-count">{data.contacts.length} 人</span></div>
          <button className="btn-add" onClick={() => setEditing({})}>加入來賓</button>
        </div>
        <div className="search-wrap"><input className="search-input" aria-label="搜尋來賓" placeholder="搜尋姓名、Email 或標籤…" value={filter} onChange={(e) => setFilter(e.target.value)} />
          <span className={`form-msg ${msg[0]}`} role="status"> {msg[1]}</span></div>
        {!shown.length ? <div className="table-empty">{data.contacts.length ? '沒有符合的人' : '還沒有來賓。可以一次貼上整份名單。'}</div> : (
          <div className="machine-table-wrap"><table className="machine-list">
            <thead><tr><th>來賓</th><th>標籤</th><th>來源</th><th /></tr></thead>
            <tbody>
              {shown.map((c) => (
                <tr key={c.id}>
                  <td><div className="mc-name-zh">{c.name || c.email}</div>{c.name && <div className="mc-name-en">{c.email}</div>}{c.unsubscribed && <div className="mc-warn">已退訂，不會收到信</div>}</td>
                  <td>{c.tags.map((t) => <span className="email-tag" key={t}>{t}</span>)}</td>
                  <td>{c.source}<div className="mc-name-en">{new Date(c.consentAt).toLocaleDateString('zh-TW')}</div></td>
                  <td className="td-actions"><button className="btn-edit-row" onClick={() => setEditing(c)}>編輯</button>
                    <button className="btn-del-row" aria-label={`刪除 ${c.name || c.email}`} onClick={() => remove(c)}>✕</button></td>
                </tr>
              ))}
            </tbody>
          </table></div>
        )}
      </div>
      {editing && <ContactDialog clubId={clubId} contact={editing.id ? editing : null} onClose={() => setEditing(null)}
                                 onSaved={(text) => { setEditing(null); setMsg(['is-success', text]); load(); }} />}
    </>
  );
}

function ContactDialog({ clubId, contact, onClose, onSaved }) {
  const [raw, setRaw] = useState('');
  const [name, setName] = useState(contact?.name || '');
  const [tags, setTags] = useState(contact?.tags.join('、') || '');
  const [source, setSource] = useState('');
  const [consent, setConsent] = useState(!!contact);
  const [error, setError] = useState('');
  const people = contact ? [{ email: contact.email, name }] : parseContacts(raw);
  const tagList = tags.split(/[,，、]/).map((t) => t.trim()).filter(Boolean);

  async function readFile(e) {
    const file = e.target.files[0];
    e.target.value = '';
    if (!file) return;
    const bytes = await file.arrayBuffer();
    let text;
    // Excel on a Chinese Windows saves CSV as Big5 unless told otherwise.
    try { text = new TextDecoder('utf-8', { fatal: true }).decode(bytes); } catch { text = new TextDecoder('big5').decode(bytes); }
    setRaw(text);
  }
  async function save(e) {
    e.preventDefault();
    try {
      const out = await apiJson('/email-contacts', { method: 'POST', body: {
        club_id: Number(clubId), source, consent,
        // Without tags typed, people already on the list keep theirs.
        contacts: people.map((p) => ({ ...p, ...(contact || tagList.length ? { tags: tagList } : {}) })) } });
      onSaved(contact ? '已更新' : `新增 ${out.added} 人、更新 ${out.updated} 人${out.invalid.length ? `，${out.invalid.length} 筆格式不正確` : ''}${out.unsubscribed ? `，其中 ${out.unsubscribed} 人先前已退訂` : ''}`);
    } catch (err) { setError(err.message); }
  }

  return (
    <div className="modal-overlay open" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <form className="modal" role="dialog" aria-label={contact ? '編輯來賓' : '加入來賓'} onSubmit={save}>
        <div className="modal-header"><h3>{contact ? '編輯來賓' : '加入來賓'}</h3><button type="button" className="modal-close" onClick={onClose} aria-label="關閉">✕</button></div>
        {contact ? <>
          <p className="modal-hint">{contact.email}</p>
          <div className="modal-field"><label htmlFor="ctName">姓名</label><input id="ctName" value={name} maxLength={100} onChange={(e) => setName(e.target.value)} /></div>
        </> : <>
          <div className="modal-field"><label htmlFor="ctRaw">一行一位，可以直接從 Excel 貼上</label>
            <textarea id="ctRaw" rows={7} value={raw} onChange={(e) => setRaw(e.target.value)} placeholder={'王小明, ming@example.com\nhua@example.com'} />
            <div className="field-hint">讀到 {people.length} 個 Email。<label className="badge-link email-file">或選擇 CSV 檔<input type="file" accept=".csv,.txt,text/csv" onChange={readFile} /></label></div></div>
          <div className="modal-field"><label htmlFor="ctSource">名單來源</label><input id="ctSource" value={source} maxLength={200} placeholder="例如 一月例會簽到表" onChange={(e) => setSource(e.target.value)} /></div>
        </>}
        <div className="modal-field"><label htmlFor="ctTags">標籤（用頓號或逗號分開）</label><input id="ctTags" value={tags} placeholder="來賓、對演講有興趣" onChange={(e) => setTags(e.target.value)} /></div>
        {!contact && <label className="email-check"><input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />這些人都同意收到分會的 Email</label>}
        <div className="form-msg is-error" role="alert">{error}</div>
        <div className="modal-actions"><button type="button" className="btn-modal-cancel" onClick={onClose}>取消</button>
          <button className="btn-modal-save" disabled={!people.length || !consent}>{contact ? '儲存' : `加入 ${people.length} 人`}</button></div>
      </form>
    </div>
  );
}
