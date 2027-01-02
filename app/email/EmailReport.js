'use client';

import { useEffect, useState } from 'react';
import { apiJson } from '@/lib/api';
import { STATUS, when } from './shared';

// A scheduled or sent email: progress, who got it, which links were clicked.
const COPY = { queued: '等待寄出', sending: '寄送中', sent: '已寄出', failed: '失敗', unknown: '不確定', skipped: '已退訂，略過', cancelled: '已停止' };
const COPY_CLASS = { sent: 'ok', failed: 'bad', unknown: 'bad' };

export default function EmailReport({ mail, clubId, reload, onBack, onOpen }) {
  const [error, setError] = useState('');
  const [html, setHtml] = useState('');
  const c = mail.counts;
  const moving = mail.status === 'sending' || (mail.status === 'scheduled' && new Date(mail.scheduledAt) - Date.now() < 60000);

  useEffect(() => {
    const t = setInterval(reload, moving ? 3000 : 30000);
    return () => clearInterval(t);
  }, [moving, reload]);
  useEffect(() => {
    apiJson('/emails/render', { method: 'POST', body: {
      club_id: Number(clubId), subject: mail.subject, preheader: mail.preheader, blocks: mail.blocks, design: mail.design } })
      .then((r) => setHtml(r.html), () => {});
  }, [mail.id, clubId]); // eslint-disable-line react-hooks/exhaustive-deps

  async function act(action, question) {
    if (question && !confirm(question)) return;
    try { await apiJson(`/emails/${mail.id}/action`, { method: 'POST', body: { action } }); setError(''); }
    catch (e) { setError(e.message); }
    reload();
  }
  async function copy() {
    try { onOpen((await apiJson('/emails', { method: 'POST', body: { club_id: Number(clubId), copy_of: mail.id } })).id); }
    catch (e) { setError(e.message); }
  }

  const stats = [['已寄出', c.sent || 0, `共 ${c.total} 人`], ['點擊連結', c.clicked, c.sent ? `${Math.round(c.clicked / c.sent * 100)}%` : ''],
    ['失敗或不確定', (c.failed || 0) + (c.unknown || 0), ''], ['退訂', mail.recipients.filter((r) => r.unsubscribed).length, '']];

  return (
    <>
      <div className="email-head">
        <button className="btn-lifecycle" onClick={onBack}>← 所有信件</button>
        <h2>{mail.subject}</h2>
        <span className={`status-badge ${STATUS[mail.status][1]}`}>{STATUS[mail.status][0]}</span>
        <span className="email-spacer" />
        {mail.status === 'sending' && <button className="btn-lifecycle" onClick={() => act('pause')}>暫停</button>}
        {mail.status === 'paused' && <button className="btn-add" onClick={() => act('resume')}>繼續寄送</button>}
        {['scheduled', 'sending', 'paused'].includes(mail.status) && (
          <button className="btn-lifecycle danger" onClick={() => act('stop', '還沒寄出的人就不會收到了，已寄出的無法收回。確定要停止嗎？')}>{mail.status === 'scheduled' ? '取消排程' : '停止寄送'}</button>)}
        {c.failed > 0 && ['sent', 'cancelled'].includes(mail.status) && <button className="btn-lifecycle" onClick={() => act('retry_failed')}>重寄失敗的 {c.failed} 人</button>}
        <button className="btn-lifecycle" onClick={copy}>複製成新的信</button>
      </div>
      {(error || mail.error) && <div className="email-notice" role="alert">{error || mail.error}</div>}
      {mail.status === 'scheduled' && <div className="email-notice">預定 {when(mail.scheduledAt)} 寄給 {c.total} 人。</div>}

      <div className="stats-row">
        {stats.map(([label, n, note]) => <div className="stat-card" key={label}><div className="stat-body"><div className="stat-value">{n}</div><div className="stat-label">{label} {note}</div></div></div>)}
      </div>

      <div className="email-layout">
        <div className="email-form">
          {mail.links.length > 0 && (
            <div className="table-card"><div className="table-header"><span className="table-title">連結點擊</span></div>
              <table className="machine-list"><tbody>
                {mail.links.map((l) => <tr key={l.url}><td className="email-url">{l.url}</td><td className="td-actions">{l.people} 人</td></tr>)}
              </tbody></table>
              <div className="field-hint email-pad">公司信箱的安全掃描也會開啟連結，實際點擊的人可能略少。</div></div>
          )}
          <div className="table-card"><div className="table-header"><span className="table-title">收件人</span></div>
            <div className="machine-table-wrap"><table className="machine-list">
              <thead><tr><th>收件人</th><th>結果</th><th>點擊</th></tr></thead>
              <tbody>
                {mail.recipients.map((r) => (
                  <tr key={r.email}>
                    <td><div className="mc-name-zh">{r.name || r.email}</div>{r.name && <div className="mc-name-en">{r.email}</div>}</td>
                    <td><span className={`mc-delivery ${COPY_CLASS[r.status] || 'wait'}`}>{COPY[r.status]}{r.sentAt && ` ${when(r.sentAt)}`}</span>
                      {r.error && <div className="mc-warn">{r.error}</div>}{r.unsubscribed && <div className="mc-warn">已退訂</div>}</td>
                    <td>{r.clicked ? '有' : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
            <div className="field-hint email-pad">「已寄出」表示 Microsoft 365 已收下。地址不存在等退信會寄到分會的寄件信箱。「不確定」的人不會自動重寄，以免收到兩封。</div></div>
        </div>
        <div className="email-preview"><div className="email-preview-bar"><span className="table-title">信件內容</span></div>
          <iframe title="信件內容" sandbox="" srcDoc={html} /></div>
      </div>
    </>
  );
}
