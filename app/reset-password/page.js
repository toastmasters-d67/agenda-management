'use client';

// Where the links in account emails end: set a new password, or confirm a
// sign-up by choosing its first one. Opening the page changes nothing.
import { useEffect, useRef, useState } from 'react';
import { apiJson } from '@/lib/api';
import { withBase } from '@/lib/basePath';
import '../login/login.css';

export default function ResetPasswordPage() {
  const [link, setLink] = useState(null);       // { username, purpose, nameZh, clubName }
  const [dead, setDead] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const token = useRef('');
  const pw = useRef(null);
  const again = useRef(null);

  useEffect(() => {
    token.current = new URLSearchParams(window.location.search).get('token') || '';
    apiJson('/auth/email-link', { method: 'POST', body: { token: token.current } })
      .then(setLink, (e) => setDead(e.message || '無法連線到伺服器'));
  }, []);

  async function submit(e) {
    e.preventDefault();
    setError('');
    if (pw.current.value.length < 6) { setError('密碼至少需要 6 個字元'); return; }
    if (pw.current.value !== again.current.value) { setError('兩次輸入的密碼不一致'); return; }
    setBusy(true);
    try {
      await apiJson('/auth/email-link/complete',
        { method: 'POST', body: { token: token.current, new_password: pw.current.value } });
      // This browser may still hold a login from before the reset.
      await fetch(withBase('/svc/auth/logout'), { method: 'POST' }).catch(() => {});
      setDone(true);
    } catch (err) {
      setError(err.message || '無法連線到伺服器');
    } finally {
      setBusy(false);
    }
  }

  const signup = link?.purpose === 'verify';
  return (
    <div className="login-card">
      <div className="login-logo"><img src={withBase('/media/toastmasters_logo.png')} alt="TM Logo" /></div>
      <h2>{!link ? '分會管理平台' : signup ? '確認信箱並設定密碼' : '設定新密碼'}</h2>
      <p className="login-subtitle">Club Management</p>
      {dead && (<>
        <div className="login-notice error" role="alert">{dead}</div>
        <a className="login-link" href={withBase('/login')}>返回登入</a>
      </>)}
      {!link && !dead && <p className="login-subtitle">讀取中…</p>}
      {done && (<>
        <div className="login-notice info" role="status">
          {signup ? '信箱已確認，帳號已啟用。' : '密碼已更新，其他裝置上的登入也已登出。'}請用帳號 <strong>{link.username}</strong> 和新密碼登入。
        </div>
        <a className="login-link" href={withBase('/login')}>前往登入</a>
      </>)}
      {link && !done && (
        <form onSubmit={submit}>
          <div className="login-field"><label>帳號</label><div className="login-readonly">{link.username}</div></div>
          {signup && (
            <div className="login-field"><label>姓名／分會</label>
              <div className="login-readonly">{link.nameZh}／{link.clubName || '—'}</div></div>
          )}
          {signup && <div className="login-notice info">如果這不是你申請的帳號，請直接關閉這個頁面。</div>}
          <input type="text" name="username" autoComplete="username" value={link.username} readOnly hidden />
          <div className="login-field"><label htmlFor="rpNew">新密碼（至少 6 字元）</label>
            <input id="rpNew" type="password" ref={pw} autoComplete="new-password" autoFocus /></div>
          <div className="login-field"><label htmlFor="rpAgain">再輸入一次</label>
            <input id="rpAgain" type="password" ref={again} autoComplete="new-password" /></div>
          <div className="login-error" role="alert">{error}</div>
          <button className="btn-login-submit" disabled={busy}>
            {busy ? (<><span className="spinner" />處理中...</>) : signup ? '啟用帳號' : '更新密碼'}
          </button>
        </form>
      )}
    </div>
  );
}
