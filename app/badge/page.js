'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { apiJson } from '@/lib/api';
import { PROFILE_STATUS, badgeError, isBadgeOnline, reportText } from '@/lib/badges';
import { usePageAuth } from '@/lib/usePageAuth';
import Sidebar from '@/components/Sidebar';
import '../machines/machines.css';
import './badge.css';

// 我的名牌 — what the signed-in member's own MQTT name badge shows.
const FIELDS = [
  ['name', '姓名', 100], ['jobTitle', '職稱', 100], ['organization', '單位／分會', 100],
  ['organizationUnit', '部門／分區', 100], ['role', '身分（例如 會長、TM）', 100], ['logoUrl', 'Logo 圖片網址', 500],
];
const toForm = (profile) => Object.fromEntries(FIELDS.map(([k]) => [k, profile?.[k] || '']));
const same = (a, b) => FIELDS.every(([k]) => a[k].trim() === b[k].trim());

export default function BadgePage() {
  const user = usePageAuth();
  const [badge, setBadge] = useState(undefined);   // undefined: loading; null: none
  const [form, setForm] = useState(toForm());
  const [msg, setMsg] = useState(null);            // { text, error }
  const [saving, setSaving] = useState(false);
  const base = useRef(null);                       // the { revision, form } being edited

  // Keeps what is being typed: the form is refilled only while untouched.
  const load = useCallback(async () => {
    const { badge: b } = await apiJson('/badge/me');
    setBadge(b);
    if (!b) return;
    setForm((f) => {
      if (base.current && !same(f, base.current.form)) return f;
      base.current = { revision: b.revision, form: toForm(b.profile) };
      return base.current.form;
    });
  }, []);

  useEffect(() => {
    if (!user) return undefined;
    load().catch((e) => setMsg({ text: `載入失敗：${e.message}`, error: true }));
    const t = setInterval(() => load().catch(() => {}), 4000);
    return () => clearInterval(t);
  }, [user, load]);

  async function save(e) {
    e.preventDefault();
    setSaving(true);
    setMsg(null);
    try {
      const r = await apiJson('/badge/me', { method: 'PUT', body: { revision: base.current.revision, profile: form } });
      base.current = { revision: r.revision, form };
      setMsg({ text: r.status === 'PENDING' ? '已儲存，等名牌完成註冊後就會送出' : '已送到名牌', error: false });
      await load();
    } catch (err) {
      setMsg({ text: err.message, error: true, stale: err.status === 409 });
      await load().catch(() => {});
    } finally { setSaving(false); }
  }

  function reload() {
    base.current = null;
    setMsg(null);
    load().catch((e) => setMsg({ text: e.message, error: true }));
  }

  const status = badge?.profileStatus && PROFILE_STATUS[badge.profileStatus];
  const suspended = badge?.status === 'SUSPENDED';
  return (
    <>
      <Sidebar active="badge" />
      <div className="main-area">
        <header className="topbar"><div className="topbar-title">我的名牌</div></header>
        <div className="content">
          {badge === undefined && (msg ? <div className="table-empty">{msg.text}</div>
            : <div className="loading-spinner"><div className="spinner" /></div>)}
          {badge === null && <div className="badge-card badge-none">你目前沒有綁定名牌。請分會幹部在「機台管理」把名牌綁定給你。</div>}
          {badge && (
            <div className="badge-layout">
              <form className="badge-card" onSubmit={save}>
                <h2>名牌上顯示的內容</h2>
                {FIELDS.map(([key, label, max]) => (
                  <div className="modal-field" key={key}>
                    <label htmlFor={`b-${key}`}>{label}{key === 'name' ? '' : '（選填）'}</label>
                    <input id={`b-${key}`} type={key === 'logoUrl' ? 'url' : 'text'} maxLength={max} required={key === 'name'}
                           value={form[key]} disabled={suspended}
                           onChange={(e) => setForm({ ...form, [key]: e.target.value })} />
                  </div>
                ))}
                <div className={`form-msg ${msg ? (msg.error ? 'is-error' : 'is-success') : ''}`} role="status">
                  {msg?.text}{msg?.stale && <button type="button" className="badge-link" onClick={reload}>捨棄我的修改，載入最新內容</button>}
                </div>
                <div className="modal-actions">
                  <button className="btn-modal-save" disabled={saving || suspended}>
                    {saving ? '傳送中…' : badge.profileStatus === 'FAILED' && base.current && same(form, base.current.form) ? '再傳一次' : '儲存並更新名牌'}
                  </button>
                </div>
              </form>

              <div>
                <div className="badge-preview" aria-label="名牌預覽">
                  <div className="badge-preview-org">{form.organization}{form.organizationUnit && ` ${form.organizationUnit}`}</div>
                  <div className="badge-preview-name">{form.name || '姓名'}</div>
                  <div>{form.jobTitle}</div>
                  <div className="badge-preview-role">{form.role}</div>
                </div>
                <p className="modal-hint">示意圖，實際排版以名牌為準。</p>
                <div className="badge-card badge-facts">
                  <div><span className={`online-dot ${isBadgeOnline(badge) ? 'on' : ''}`} />{isBadgeOnline(badge) ? '在線' : '離線'}・{badge.name || badge.deviceSn}</div>
                  {suspended && <div className="mc-warn">名牌停用中，請聯絡分會幹部</div>}
                  {status && <div className={`mc-delivery ${status[1]}`}>{status[0]}{badge.profileStatus === 'FAILED' && `：${badgeError(badge.profileError)}`}</div>}
                  {reportText(badge) && <div>{reportText(badge)}</div>}
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </>
  );
}
