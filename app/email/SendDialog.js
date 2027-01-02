'use client';

import { useEffect, useState } from 'react';
import { apiJson } from '@/lib/api';

// The last look before sending: who gets it, from whom, and when. `confirm`
// ties the answer to exactly this email and these people.
export default function SendDialog({ mail, onClose, onSent }) {
  const [check, setCheck] = useState(null);
  const [later, setLater] = useState(false);
  const [at, setAt] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const load = () => apiJson(`/emails/${mail.id}/preflight`).then(setCheck, (e) => setError(e.message));
  useEffect(() => { load(); }, [mail.id]); // eslint-disable-line react-hooks/exhaustive-deps

  async function send() {
    setBusy(true);
    setError('');
    try {
      await apiJson(`/emails/${mail.id}/send`, { method: 'POST', body: {
        confirm: check.confirm, scheduled_at: later ? new Date(at).toISOString() : null } });
      onSent();
    } catch (e) {
      setError(e.message);
      await load();
      setBusy(false);
    }
  }

  const blocked = !check || check.problems.length > 0;
  return (
    <div className="modal-overlay open" onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <div className="modal" role="dialog" aria-label="寄出信件">
        <div className="modal-header"><h3>寄出信件</h3><button className="modal-close" onClick={onClose} disabled={busy} aria-label="關閉">✕</button></div>
        {!check && !error && <div className="loading-spinner"><div className="spinner" /></div>}
        {check?.problems.length > 0 && <>
          <p className="modal-hint">寄出前還要處理：</p>
          <ul className="email-problems">{check.problems.map((p) => <li key={p}>{p}</li>)}</ul></>}
        {!blocked && <>
          <p className="email-count"><b>{check.count}</b> 位收件人</p>
          <p className="modal-hint">寄件人：{check.senderName}（{check.sender}）<br />大約 {check.minutes} 分鐘寄完，寄出後無法收回。</p>
          <details className="email-people"><summary>查看收件人</summary>
            <ul>{check.recipients.map((p) => <li key={p.email}>{p.name} <span className="mc-muted">{p.email}</span></li>)}</ul></details>
          <label className="email-check"><input type="radio" name="when" checked={!later} onChange={() => setLater(false)} />現在寄出</label>
          <label className="email-check"><input type="radio" name="when" checked={later} onChange={() => setLater(true)} />排程
            <input type="datetime-local" aria-label="排程時間" value={at} disabled={!later} onChange={(e) => setAt(e.target.value)} /></label>
        </>}
        <div className="form-msg is-error" role="alert">{error}</div>
        <div className="modal-actions">
          <button className="btn-modal-cancel" onClick={onClose} disabled={busy}>取消</button>
          {!blocked && <button className="btn-modal-save" onClick={send} disabled={busy || (later && !at)}>
            {busy ? '處理中…' : later ? `排程寄給 ${check.count} 人` : `寄給 ${check.count} 人`}</button>}
        </div>
      </div>
    </div>
  );
}
