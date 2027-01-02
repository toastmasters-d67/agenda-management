'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { apiJson } from '@/lib/api';
import { usePageAuth } from '@/lib/usePageAuth';
import Sidebar from '@/components/Sidebar';
import SearchableSelect from '@/components/SearchableSelect';
import EmailEditor from './EmailEditor';
import EmailReport from './EmailReport';
import Contacts from './Contacts';
import { STATUS, agendaName, agendasPath, when } from './shared';
import '../machines/machines.css';
import './email.css';

// Email 行銷 — a club's emails to its members and guests. Club admins and above.
// An email is a list of blocks; the server turns them into HTML (api/_mail.py),
// for the preview here and for the copies that go out alike.
const TABS = [['mails', '信件'], ['contacts', '名單'], ['settings', '寄件設定']];

export default function EmailPage() {
  const user = usePageAuth({ admin: true });
  const isSystem = user?.role === 'system_admin';
  const [clubs, setClubs] = useState([]);
  const [picked, setPicked] = useState('');
  const clubId = isSystem ? picked : String(user?.club_id || '');
  const [tab, setTab] = useState('mails');
  const [openId, setOpenId] = useState(null);
  const editor = useRef(null);          // the open editor's "may I leave?" check

  useEffect(() => { if (isSystem) apiJson('/clubs').then(setClubs, () => {}); }, [isSystem]);

  const leave = () => !editor.current || editor.current();
  const open = (id) => { if (leave()) { editor.current = null; setOpenId(id); } };

  return (
    <>
      <Sidebar active="email" />
      <div className="main-area">
        <header className="topbar"><div className="topbar-title">Email 行銷</div></header>
        <div className="content">
          {isSystem && !openId && (
            <div className="picker-card">
              <span className="picker-label">分會</span>
              <SearchableSelect key={clubs.length} defaultValue={picked} className="picker-select" placeholder="輸入分會名稱搜尋…"
                                emptyText="找不到符合的分會" onChange={(e) => setPicked(e.target.value)}>
                <option value="">— 請選擇分會 —</option>
                {clubs.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
              </SearchableSelect>
            </div>
          )}
          {openId ? <Mail key={openId} id={openId} clubId={clubId} guard={editor} onBack={() => open(null)} onOpen={open} />
            : user && !clubId ? <div className="table-card"><div className="table-empty">先選一個分會，就能看到它的信件與名單。</div></div>
            : clubId && (
              <ClubGate key={clubId} clubId={clubId}>
                <div className="email-tabs" role="tablist">
                  {TABS.map(([key, label]) => (
                    <button key={key} role="tab" aria-selected={tab === key} className={tab === key ? 'on' : ''} onClick={() => setTab(key)}>{label}</button>
                  ))}
                </div>
                {tab === 'mails' && <MailList key={clubId} clubId={clubId} onOpen={open} />}
                {tab === 'contacts' && <Contacts key={clubId} clubId={clubId} />}
                {tab === 'settings' && <Settings key={clubId} clubId={clubId} />}
              </ClubGate>
            )}
        </div>
      </div>
    </>
  );
}

// Only a club with a mailbox of its own uses this; until then there is just
// the form that sets one.
function ClubGate({ clubId, children }) {
  const [sender, setSender] = useState(null);      // null: not known yet
  const [error, setError] = useState('');
  useEffect(() => {
    apiJson(`/email-settings?club_id=${clubId}`).then((s) => setSender(s.senderEmail), (e) => setError(e.message));
  }, [clubId]);
  if (sender) return children;
  if (error) return <div className="table-empty" role="alert">{error}</div>;
  if (sender === null) return <div className="loading-spinner"><div className="spinner" /></div>;
  return (<>
    <div className="email-notice">這個分會還沒有設定寄件信箱。Email 功能只提供給有自己信箱的分會，設定好就能開始使用。</div>
    <Settings clubId={clubId} onSender={setSender} />
  </>);
}

// One email: the editor while it is a draft, how the sending went after that.
function Mail({ id, clubId, guard, onBack, onOpen }) {
  const [mail, setMail] = useState(null);
  const [error, setError] = useState('');
  const load = useCallback(() => apiJson(`/emails/${id}`).then((m) => { setMail(m); setError(''); }, (e) => setError(e.message)), [id]);
  useEffect(() => { load(); }, [load]);
  if (!mail) return error ? <div className="table-empty" role="alert">{error}</div> : <div className="loading-spinner"><div className="spinner" /></div>;
  const View = mail.status === 'draft' ? EmailEditor : EmailReport;
  return <View mail={mail} clubId={String(mail.clubId || clubId)} guard={guard} reload={load} onBack={onBack} onOpen={onOpen} />;
}

function MailList({ clubId, onOpen }) {
  const [list, setList] = useState(null);
  const [settings, setSettings] = useState(null);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    apiJson(`/emails?club_id=${clubId}`).then(setList, (e) => { setList([]); setError(e.message); });
    apiJson(`/email-settings?club_id=${clubId}`).then(setSettings, () => {});
  }, [clubId]);

  return (
    <>
      {settings?.unavailable && <div className="email-notice">{settings.unavailable} 現在可以先寫信、整理名單。</div>}
      <div className="table-card">
        <div className="table-header">
          <div className="table-header-left"><span className="table-title">信件</span>{list && <span className="badge-count">{list.length} 封</span>}</div>
          <button className="btn-add" onClick={() => setCreating(true)}>寫新的信</button>
        </div>
        <div className="form-msg is-error" role="alert">{error}</div>
        {!list ? <div className="loading-spinner"><div className="spinner" /></div>
          : !list.length ? <div className="table-empty">還沒有信件。按「寫新的信」，從邀請、回顧或電子報範本開始。</div> : (
            <div className="machine-table-wrap">
              <table className="machine-list">
                <thead><tr><th>主旨</th><th>狀態</th><th>寄出</th><th>點擊</th><th /></tr></thead>
                <tbody>
                  {list.map((m) => (
                    <tr key={m.id}>
                      <td><div className="mc-name-zh">{m.subject || '（沒有主旨）'}</div>
                        <div className="mc-name-en">{m.status === 'scheduled' ? `預定 ${when(m.scheduledAt)} 寄出` : m.startedAt ? `${when(m.startedAt)} 寄出` : `${when(m.updatedAt)} 修改`}</div></td>
                      <td><span className={`status-badge ${STATUS[m.status][1]}`}>{STATUS[m.status][0]}</span></td>
                      <td>{m.counts.total ? `${m.counts.sent || 0} / ${m.counts.total}` : '—'}</td>
                      <td>{m.counts.total ? `${m.counts.clicked} 人` : '—'}</td>
                      <td className="td-actions"><button className="btn-edit-row" onClick={() => onOpen(m.id)}>{m.status === 'draft' ? '編輯' : '查看'}</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
      </div>
      {creating && <NewMail clubId={clubId} onClose={() => setCreating(false)} onOpen={onOpen} />}
    </>
  );
}

const TEMPLATES = [
  ['invite', '例會邀請', '主題、時間地點、講者和報名按鈕'],
  ['recap', '例會回顧', '精彩片段、合照和講者'],
  ['newsletter', '電子報', '近期消息加上下一場例會'],
  ['post', '用社群貼文', '把寫好的貼文文案和圖片變成信'],
  ['blank', '空白', '自己從頭排'],
];

function NewMail({ clubId, onClose, onOpen }) {
  const [template, setTemplate] = useState('invite');
  const [agendas, setAgendas] = useState([]);
  const [posts, setPosts] = useState([]);
  const [agendaId, setAgendaId] = useState('');
  const [postId, setPostId] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    apiJson(agendasPath(clubId)).then((r) => setAgendas(r.items), () => {});
    apiJson(`/social-posts?club_id=${clubId}`).then((all) => setPosts(all.filter((p) => !['pending', 'rejected'].includes(p.reviewState))), () => {});
  }, [clubId]);

  async function create(e) {
    e.preventDefault();
    setBusy(true);
    try {
      const body = { club_id: Number(clubId), agenda_id: Number(agendaId) || null };
      if (template === 'post') body.post_id = Number(postId); else body.template = template;
      const { id } = await apiJson('/emails', { method: 'POST', body });
      onOpen(id);
    } catch (err) { setError(err.message); setBusy(false); }
  }

  return (
    <div className="modal-overlay open" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <form className="modal email-new" role="dialog" aria-label="寫新的信" onSubmit={create}>
        <div className="modal-header"><h3>寫新的信</h3><button type="button" className="modal-close" onClick={onClose} aria-label="關閉">✕</button></div>
        <fieldset className="email-templates">
          <legend>從哪裡開始</legend>
          {TEMPLATES.map(([key, name, what]) => (
            <label key={key} className={template === key ? 'on' : ''}>
              <input type="radio" name="tpl" checked={template === key} onChange={() => setTemplate(key)} />
              <span><b>{name}</b>{what}</span>
            </label>
          ))}
        </fieldset>
        {template === 'post' ? (
          <div className="modal-field"><label htmlFor="nmPost">貼文（待核可的不會列出）</label>
            <select id="nmPost" required value={postId} onChange={(e) => setPostId(e.target.value)}>
              <option value="">{posts.length ? '請選擇' : '沒有可用的貼文'}</option>
              {posts.map((p) => <option key={p.id} value={p.id}>{p.title || `貼文 #${p.id}`}</option>)}
            </select></div>
        ) : template !== 'blank' && (
          <div className="modal-field"><label htmlFor="nmAgenda">帶入哪一場例會的資訊</label>
            <select id="nmAgenda" value={agendaId} onChange={(e) => setAgendaId(e.target.value)}>
              <option value="">先不選</option>
              {agendas.map((a) => <option key={a.id} value={a.id}>{agendaName(a)}</option>)}
            </select></div>
        )}
        <div className="form-msg is-error" role="alert">{error}</div>
        <div className="modal-actions">
          <button type="button" className="btn-modal-cancel" onClick={onClose}>取消</button>
          <button className="btn-modal-save" disabled={busy}>{busy ? '建立中…' : '開始編輯'}</button>
        </div>
      </form>
    </div>
  );
}

// A club picks its own mailbox by entering a code sent to it.
function SenderCode({ path, settings, onDone }) {
  const [open, setOpen] = useState(!settings.senderEmail);
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [sentTo, setSentTo] = useState('');
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(['', '']);

  async function call(url, body, then) {
    setBusy(true);
    setMsg(['', '']);
    try { then(await apiJson(path.replace('/email-settings', `/email-settings/${url}`), { method: 'POST', body })); }
    catch (err) { setMsg(['is-error', err.message]); }
    finally { setBusy(false); }
  }
  const sendCode = (address) => call('sender', { email: address }, (r) => {
    setSentTo(r.email);
    setCode('');
    setMsg(['is-success', `驗證碼已寄到 ${r.email}，15 分鐘內有效`]);
  });
  function submit(e) {
    e.preventDefault();
    if (!sentTo) { sendCode(email); return; }
    call('sender/confirm', { code }, (r) => {
      onDone(r.senderEmail);
      setSentTo('');
      setEmail('');
      setOpen(false);
      setMsg(['is-success', '寄件信箱已設定']);
    });
  }

  return (
    <form className="table-card email-settings" onSubmit={submit}>
      <div className="modal-field"><label htmlFor="esOwn">寄件信箱</label>
        {settings.senderEmail && <div>{settings.senderEmail} {!open && <button type="button" className="badge-link" onClick={() => { setOpen(true); setMsg(['', '']); }}>更換</button>}</div>}
        {open && !sentTo && (<>
          <input id="esOwn" type="email" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder={`club@${settings.senderDomain}`} />
          <div className="field-hint">填分會自己的 @{settings.senderDomain} 信箱，系統會寄驗證碼過去。一個信箱只能給一個分會。</div>
        </>)}
        {open && sentTo && (<>
          <input id="esOwn" required inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}" maxLength={6} autoFocus
            title="6 位數字" aria-label="驗證碼" value={code} onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))} placeholder="6 位數驗證碼" />
          <div className="field-hint">
            <button type="button" className="badge-link" disabled={busy} onClick={() => sendCode(sentTo)}>重新寄送</button>{' '}
            <button type="button" className="badge-link" disabled={busy} onClick={() => { setSentTo(''); setMsg(['', '']); }}>改用其他信箱</button>
          </div>
        </>)}
      </div>
      <div className="modal-actions"><span className={`form-msg ${msg[0]}`} role="status">{msg[1]}</span>
        {open && settings.senderEmail && !sentTo && <button type="button" className="btn-modal-cancel" onClick={() => setOpen(false)}>取消</button>}
        {open && <button className="btn-modal-save" disabled={busy}>{busy ? '處理中…' : sentTo ? '確認' : '寄驗證碼'}</button>}</div>
    </form>
  );
}

function Settings({ clubId, onSender }) {
  const [s, setS] = useState(null);
  const [msg, setMsg] = useState(['', '']);
  const path = `/email-settings?club_id=${clubId}`;
  useEffect(() => { apiJson(path).then(setS, (e) => setMsg(['is-error', e.message])); }, [path]);
  if (!s) return msg[1] ? <div className="table-empty" role="alert">{msg[1]}</div> : <div className="loading-spinner"><div className="spinner" /></div>;
  const field = (key) => ({ value: s[key], onChange: (e) => { setS({ ...s, [key]: e.target.value }); setMsg(['', '']); } });

  async function save(e) {
    e.preventDefault();
    try {
      await apiJson(path, { method: 'PUT', body: {
        reply_to: s.replyTo, footer: s.footer, ...(s.canSetSender ? { sender_email: s.senderEmail } : {}) } });
      setMsg(['is-success', '已儲存']);
      if (s.canSetSender && s.senderEmail.trim()) onSender?.(s.senderEmail.trim());
    } catch (err) { setMsg(['is-error', err.message]); }
  }

  const byCode = !s.canSetSender && s.canVerifySender;
  return (<>
    {byCode && <SenderCode path={path} settings={s} onDone={(senderEmail) => { setS((old) => ({ ...old, senderEmail })); onSender?.(senderEmail); }} />}
    <form className="table-card email-settings" onSubmit={save}>
      {s.unavailable && <div className="email-notice">{s.unavailable}</div>}
      {!byCode && <div className="modal-field"><label htmlFor="esFrom">寄件信箱</label>
        <input id="esFrom" type="email" {...field('senderEmail')} disabled={!s.canSetSender} placeholder={s.senderDomain ? `club@${s.senderDomain}` : ''} />
        <div className="field-hint">{s.canSetSender ? '要是 Microsoft 365 裡已開放給這個系統寄信的信箱，一個信箱只能給一個分會。' : '由系統管理員設定。'}</div></div>}
      <div className="modal-field"><label htmlFor="esName">寄件人名稱</label>
        <input id="esName" value={s.clubName} readOnly disabled />
        <div className="field-hint">固定是分會名稱，要改請到「分會管理」。</div></div>
      <div className="modal-field"><label htmlFor="esReply">回信寄到</label>
        <input id="esReply" type="email" {...field('replyTo')} placeholder="不填就回到寄件信箱" /></div>
      <div className="modal-field"><label htmlFor="esFoot">頁尾文字</label>
        <textarea id="esFoot" rows={3} maxLength={500} {...field('footer')} placeholder="例如例會地址、聯絡方式" />
        <div className="field-hint">每封信最下面都會有分會名稱、這段文字和取消訂閱連結。</div></div>
      <div className="modal-actions"><span className={`form-msg ${msg[0]}`} role="status">{msg[1]}</span><button className="btn-modal-save">儲存設定</button></div>
    </form>
  </>);
}
