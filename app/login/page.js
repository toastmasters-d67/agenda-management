'use client';

import { useEffect, useRef, useState } from 'react';
import { apiJson } from '@/lib/api';
import { setAuth, clearActiveClub } from '@/lib/auth';
import './login.css';
import { withBase } from '@/lib/basePath';
import SearchableSelect from '@/components/SearchableSelect';

/**
 * Where to go once logged in.
 *
 * `next` arrives from the middleware when someone was sent here mid-flow —
 * most often from the OAuth consent screen, which is reached from outside the
 * app. It is a query parameter, so it is attacker-controllable, and only
 * same-origin destinations are honoured.
 */
function afterLogin() {
  const target = new URLSearchParams(window.location.search).get('next') || '';
  try {
    // Resolve against this origin and insist the result stayed on it. That
    // rejects "//evil.example" and its backslash variants without any string
    // picking, which is where open-redirect checks usually go wrong.
    const u = new URL(target, window.location.origin);
    if (u.origin === window.location.origin) return u.pathname + u.search;
  } catch {
    /* not a usable path — fall through */
  }
  return '/home';
}

// The sign-up ticket is a JWT from our own server; the page only reads the
// name / email out of it to prefill the form. The server re-verifies it.
function readTicket(ticket) {
  try {
    const b64 = ticket.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    return null;
  }
}

function startMicrosoft() {
  const next = new URLSearchParams(window.location.search).get('next') || '';
  window.location.href = withBase(`/svc/auth/microsoft/start${next ? `?next=${encodeURIComponent(next)}` : ''}`);
}

function MicrosoftButton({ label }) {
  return (
    <button type="button" className="btn-microsoft" onClick={startMicrosoft}>
      <svg width="16" height="16" viewBox="0 0 21 21" aria-hidden="true">
        <rect x="1" y="1" width="9" height="9" fill="#f25022" />
        <rect x="11" y="1" width="9" height="9" fill="#7fba00" />
        <rect x="1" y="11" width="9" height="9" fill="#00a4ef" />
        <rect x="11" y="11" width="9" height="9" fill="#ffb900" />
      </svg>
      {label}
    </button>
  );
}

// Who reviews the request — mirrors the routing in the backend's register().
function approverFor(clubVal) {
  return clubVal ? '分會管理員' : '系統管理員';
}

// The club is optional: a fresh deployment has no clubs yet, and a request
// without one goes to the system admins, who place it on approval.
function ClubSelect({ selectRef, clubs, style, required = false }) {
  return (
    <div className="login-field">
      <label>{required ? '所屬分會' : '所屬分會（選填）'}</label>
      <SearchableSelect selectRef={selectRef} style={{ display: 'block', ...style }}
                        placeholder="輸入分會名稱搜尋…" emptyText="找不到符合的分會">
        <option value="">{required ? '— 請選擇 —' : '— 不確定／清單中沒有 —'}</option>
        {clubs.map((c) => (<option key={c.id} value={c.id}>{c.name}</option>))}
      </SearchableSelect>
      <div style={{ fontSize: 11, color: '#94a3b8', marginTop: 4, lineHeight: 1.5 }}>
        {required ? '驗證後會直接以一般會員加入這個分會。' : clubs.length
          ? '未選擇分會時，由系統管理員審核並為你分派分會與角色。'
          : '目前系統尚未建立分會，申請會由系統管理員審核並分派。'}
      </div>
    </div>
  );
}

export default function LoginPage() {
  const [tab, setTab] = useState('login');
  const [loginError, setLoginError] = useState('');
  const [loginBusy, setLoginBusy] = useState(false);
  const [registerError, setRegisterError] = useState('');
  const [registerBusy, setRegisterBusy] = useState(false);
  const [registered, setRegisteredUsername] = useState(null);

  const loginUsernameRef = useRef(null);
  const loginPasswordRef = useRef(null);
  const registerUsernameRef = useRef(null);
  const registerNameEnRef = useRef(null);
  const registerNameZhRef = useRef(null);
  const registerClubRef = useRef(null);
  const registerPasswordRef = useRef(null);
  const clubsLoadedRef = useRef(false);

  // What needs this server to be able to send email: { reset, signupDomain }
  const [mail, setMail] = useState({ reset: false, signupDomain: '' });
  const [forgot, setForgot] = useState(null);          // null | 'ask' | 'sent'
  const forgotRef = useRef(null);
  const [method, setMethod] = useState('admin');       // 'admin' | 'email'
  const registerEmailRef = useRef(null);

  const [clubs, setClubs] = useState([]);
  const [msEnabled, setMsEnabled] = useState(false);
  const [notice, setNotice] = useState(null);          // { kind: 'info'|'error', text }
  const [msSignup, setMsSignup] = useState(null);      // { ticket, name, email }
  const [msSignupDone, setMsSignupDone] = useState(null);
  const msNameEnRef = useRef(null);
  const msNameZhRef = useRef(null);
  const msClubRef = useRef(null);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    if (params.get('ms_error')) {
      setNotice({ kind: 'error', text: params.get('ms_error') });
    } else if (params.get('ms_status') === 'pending') {
      setNotice({ kind: 'info', text: '你的帳號尚待審核，請等待管理員批准後再登入。' });
    }
    const ticket = params.get('ms_signup');
    if (ticket) {
      const t = readTicket(ticket);
      if (t) {
        setMsSignup({ ticket, name: t.name || '', email: t.email || '' });
        loadRegisterClubs();
      }
    }
    // Drop the one-shot parameters so a reload does not replay them.
    if (params.has('ms_error') || params.has('ms_status') || params.has('ms_signup')) {
      ['ms_error', 'ms_status', 'ms_signup'].forEach((k) => params.delete(k));
      const qs = params.toString();
      window.history.replaceState(null, '', withBase(`/login${qs ? `?${qs}` : ''}`));
    }
    apiJson('/auth/email/config').then(setMail).catch(() => {});
    apiJson('/auth/microsoft/config').then((d) => setMsEnabled(!!d.enabled)).catch(() => {});
  }, []);

  async function doMsRegister() {
    const name_en = msNameEnRef.current.value.trim();
    const name_zh = msNameZhRef.current.value.trim();
    const clubVal = msClubRef.current.value;
    setRegisterError('');
    if (!name_en) { setRegisterError('請輸入英文姓名'); return; }
    if (!name_zh) { setRegisterError('請輸入中文姓名'); return; }
    setRegisterBusy(true);
    try {
      const data = await apiJson('/auth/microsoft/register', {
        method: 'POST',
        body: { ticket: msSignup.ticket, name_en, name_zh, club_id: clubVal ? parseInt(clubVal) : null },
      });
      setMsSignupDone({ username: data.username, approver: approverFor(clubVal) });
    } catch (e) {
      setRegisterError(e.message || '無法連線到伺服器');
    } finally {
      setRegisterBusy(false);
    }
  }

  function switchTab(next) {
    setTab(next);
    setLoginError('');
    setRegisterError('');
    setForgot(null);
    if (next === 'register') loadRegisterClubs();
  }

  async function doForgot(e) {
    e.preventDefault();
    const account = forgotRef.current.value.trim();
    setLoginError('');
    if (!account) { setLoginError('請輸入帳號或 Email'); return; }
    setLoginBusy(true);
    try {
      await apiJson('/auth/forgot-password', { method: 'POST', body: { account } });
      setForgot('sent');
    } catch (err) {
      setLoginError(err.message || '無法連線到伺服器');
    } finally {
      setLoginBusy(false);
    }
  }

  async function sendVerification(body) {
    setRegisterError('');
    setRegisterBusy(true);
    try {
      await apiJson('/auth/register/email', { method: 'POST', body });
      setRegisteredUsername({ username: body.username, email: body.email, body, sent: (registered?.sent || 0) + 1 });
    } catch (e) {
      setRegisterError(e.message || '無法連線到伺服器');
    } finally {
      setRegisterBusy(false);
    }
  }

  async function loadRegisterClubs() {
    if (clubsLoadedRef.current) return;
    try {
      const data = await apiJson('/clubs');
      setClubs(data);
      clubsLoadedRef.current = true;
    } catch {
      // ignore — club picker just stays empty
    }
  }

  async function doLogin() {
    const username = loginUsernameRef.current.value.trim();
    const password = loginPasswordRef.current.value;
    setLoginError('');
    if (!username || !password) { setLoginError('請填寫帳號和密碼'); return; }
    setLoginBusy(true);
    try {
      const data = await apiJson('/auth/login', { method: 'POST', body: { username, password } });
      // A fresh session starts in the primary club; the next page's
      // /auth/verify fills in the memberships for the club switcher.
      clearActiveClub();
      setAuth(data.username, data.role, data.club_id, data.must_change_pw, []);
      window.location.href = withBase(data.must_change_pw ? '/change-password' : afterLogin());
    } catch (e) {
      setLoginError(e.message || '無法連線到伺服器，請確認後端已啟動');
    } finally {
      setLoginBusy(false);
    }
  }

  async function doRegister() {
    const username = registerUsernameRef.current.value.trim();
    const name_en = registerNameEnRef.current.value.trim();
    const name_zh = registerNameZhRef.current.value.trim();
    const clubVal = registerClubRef.current.value;
    const byEmail = method === 'email';
    const password = byEmail ? '' : registerPasswordRef.current.value;
    setRegisterError('');
    if (!username) { setRegisterError('請填寫帳號'); return; }
    if (!byEmail && !password) { setRegisterError('請填寫密碼'); return; }
    if (!name_en) { setRegisterError('請輸入英文姓名'); return; }
    if (!name_zh) { setRegisterError('請輸入中文姓名'); return; }
    const club_id = clubVal ? parseInt(clubVal) : null;
    if (byEmail) {
      // Accept the whole address or only the part before the @.
      const typed = registerEmailRef.current.value.trim().toLowerCase();
      if (!typed) { setRegisterError('請填寫信箱'); return; }
      if (!club_id) { setRegisterError('請選擇所屬分會'); return; }
      const email = typed.includes('@') ? typed : `${typed}@${mail.signupDomain}`;
      await sendVerification({ username, name_en, name_zh, club_id, email });
      return;
    }
    setRegisterBusy(true);
    try {
      await apiJson('/auth/register', { method: 'POST', body: { username, password, name_en, name_zh, club_id } });
      setRegisteredUsername({ username, approver: approverFor(clubVal) });
    } catch (e) {
      setRegisterError(e.message || '無法連線到伺服器，請確認後端已啟動');
    } finally {
      setRegisterBusy(false);
    }
  }

  return (
    <div className="login-card">
      <div className="login-logo">
        <img src={withBase('/media/toastmasters_logo.png')} alt="TM Logo" />
      </div>
      <h2>分會管理平台</h2>
      <p className="login-subtitle">Club Management</p>

      {notice && <div className={`login-notice ${notice.kind}`}>{notice.text}</div>}

      {msSignup ? (
        msSignupDone ? (
          <div style={{ textAlign: 'center', padding: '8px 0' }}>
            <div style={{ fontSize: 36, marginBottom: 14 }}>✅</div>
            <div style={{ fontWeight: 700, fontSize: 15, color: '#0f172a', marginBottom: 8 }}>申請已提交！</div>
            <div style={{ fontSize: 12, color: '#64748b', lineHeight: 1.7, marginBottom: 18 }}>
              請等待{msSignupDone.approver}審核，通過後用 Microsoft 帳號登入即可。<br />
              （系統帳號：<strong>{msSignupDone.username}</strong>）
            </div>
            <a href={withBase('/login')} style={{ color: '#004165', fontSize: 13, fontWeight: 600, textDecoration: 'none' }}>← 返回登入</a>
          </div>
        ) : (
          <div>
            <div className="login-notice info">
              這個 Microsoft 帳號還沒有對應的系統帳號。填寫以下資料送出申請，管理員審核後即可登入。
            </div>
            {msSignup.email && (
              <div className="login-field">
                <label>Email</label>
                <div className="login-readonly">{msSignup.email}</div>
              </div>
            )}
            <div className="login-field">
              <label>英文姓名 English Name</label>
              <input type="text" ref={msNameEnRef} defaultValue={msSignup.name} placeholder="e.g. John Smith" />
            </div>
            <div className="login-field">
              <label>中文姓名</label>
              <input type="text" ref={msNameZhRef} placeholder="e.g. 王小明" />
            </div>
            <ClubSelect selectRef={msClubRef} clubs={clubs} />
            <div className="login-error">{registerError}</div>
            <button className="btn-login-submit" disabled={registerBusy} onClick={doMsRegister}>
              {registerBusy ? (<><span className="spinner" />處理中...</>) : '提交申請'}
            </button>
            <p style={{ marginTop: 14, fontSize: 12 }}>
              <a href={withBase('/login')} style={{ color: '#004165' }}>取消</a>
            </p>
          </div>
        )
      ) : (<>
      <div className="login-tabs">
        <button className={`login-tab ${tab === 'login' ? 'active' : ''}`} onClick={() => switchTab('login')}>登入</button>
        <button className={`login-tab ${tab === 'register' ? 'active' : ''}`} onClick={() => switchTab('register')}>註冊</button>
      </div>

      {tab === 'login' && forgot && (
        forgot === 'sent' ? (<>
          <div className="login-notice info" role="status">
            如果這個帳號有登記 Email，重設密碼的信已經寄出，連結一小時內有效。<br />
            幾分鐘後還是沒收到，請先看垃圾信件匣；帳號可能沒有登記 Email，請聯絡分會管理員。
          </div>
          <button type="button" className="login-link" onClick={() => setForgot(null)}>返回登入</button>
        </>) : mail.reset ? (
          <form onSubmit={doForgot}>
            <div className="login-field">
              <label htmlFor="forgotAccount">帳號或 Email</label>
              <input id="forgotAccount" type="text" ref={forgotRef} defaultValue={loginUsernameRef.current?.value || ''} autoFocus />
            </div>
            <div className="login-error" role="alert">{loginError}</div>
            <button className="btn-login-submit" disabled={loginBusy}>
              {loginBusy ? (<><span className="spinner" />處理中...</>) : '寄送重設密碼信'}
            </button>
            <p className="login-forgot"><button type="button" className="login-link" onClick={() => { setForgot(null); setLoginError(''); }}>返回登入</button></p>
          </form>
        ) : (<>
          <div className="login-notice info">目前無法用 Email 重設密碼，請聯絡分會管理員替你重設。</div>
          <button type="button" className="login-link" onClick={() => setForgot(null)}>返回登入</button>
        </>)
      )}

      {tab === 'login' && !forgot && (
        <div id="loginForm">
          <div className="login-field">
            <label>帳號</label>
            <input
              type="text"
              ref={loginUsernameRef}
              placeholder="請輸入帳號"
              onKeyDown={(e) => { if (e.key === 'Enter') loginPasswordRef.current?.focus(); }}
            />
          </div>
          <div className="login-field">
            <label>密碼</label>
            <input
              type="password"
              ref={loginPasswordRef}
              placeholder="請輸入密碼"
              onKeyDown={(e) => { if (e.key === 'Enter') doLogin(); }}
            />
          </div>
          <div className="login-error">{loginError}</div>
          <button className="btn-login-submit" disabled={loginBusy} onClick={doLogin}>
            {loginBusy ? (<><span className="spinner" />處理中...</>) : '登入'}
          </button>
          <p className="login-forgot"><button type="button" className="login-link" onClick={() => { setForgot('ask'); setLoginError(''); }}>忘記密碼？</button></p>
          {msEnabled && (
            <>
              <div className="login-divider">或</div>
              <MicrosoftButton label="使用 Microsoft 帳號登入" />
            </>
          )}
        </div>
      )}

      {tab === 'register' && (
        <div id="registerForm">
          {registered?.email ? (
            <div style={{ padding: '8px 0' }}>
              <div style={{ fontWeight: 700, fontSize: 15, color: '#0f172a', marginBottom: 8 }}>請到信箱完成驗證</div>
              <div style={{ fontSize: 13, color: '#64748b', lineHeight: 1.7, marginBottom: 14, wordBreak: 'break-word' }} role="status">
                {registered.sent > 1 ? '已重新寄出驗證信到 ' : '驗證信已寄到 '}<strong>{registered.email}</strong>。
                打開信中的連結並設定密碼，就能用帳號 <strong>{registered.username}</strong> 登入，不需要等管理員審核。連結 24 小時內有效。
              </div>
              <div className="login-error" role="alert">{registerError}</div>
              <button type="button" className="login-link" disabled={registerBusy} onClick={() => sendVerification(registered.body)}>
                {registerBusy ? '寄送中…' : '沒收到？重新寄送'}
              </button>
              <p className="login-forgot"><button type="button" className="login-link" onClick={() => switchTab('login')}>返回登入</button></p>
            </div>
          ) : registered ? (
            <div style={{ textAlign: 'center', padding: '16px 0 8px' }}>
              <div style={{ fontSize: 36, marginBottom: 14 }}>✅</div>
              <div style={{ fontWeight: 700, fontSize: 15, color: '#0f172a', marginBottom: 8 }}>申請已提交！</div>
              <div style={{ fontSize: 12, color: '#64748b', lineHeight: 1.7, marginBottom: 18 }}>
                帳號 <strong>{registered.username}</strong> 已成功送出，<br />
                請等待{registered.approver}審核批准後即可登入。
              </div>
              <a href="#" onClick={(e) => { e.preventDefault(); switchTab('login'); }} style={{ color: '#004165', fontSize: 13, fontWeight: 600, textDecoration: 'none' }}>
                ← 返回登入
              </a>
            </div>
          ) : (
            <div id="registerFields">
              {mail.signupDomain && (
                <fieldset className="login-methods">
                  <legend>審核方式</legend>
                  <label><input type="radio" name="method" checked={method === 'admin'} onChange={() => setMethod('admin')} />
                    <span>管理員審核<small>送出後等管理員批准</small></span></label>
                  <label><input type="radio" name="method" checked={method === 'email'} onChange={() => setMethod('email')} />
                    <span>信箱驗證<small>有 @{mail.signupDomain} 信箱的人，收信確認後即可登入</small></span></label>
                </fieldset>
              )}
              {method === 'email' && (
                <div className="login-field">
                  <label htmlFor="regEmail">{mail.signupDomain} 信箱</label>
                  <input id="regEmail" type="email" ref={registerEmailRef} placeholder={`name@${mail.signupDomain}`} />
                </div>
              )}
              <div className="login-field">
                <label>帳號（至少 3 字元）</label>
                <input
                  type="text"
                  ref={registerUsernameRef}
                  placeholder="請輸入帳號"
                  onKeyDown={(e) => { if (e.key === 'Enter') registerNameEnRef.current?.focus(); }}
                />
              </div>
              <div className="login-field">
                <label>英文姓名 English Name</label>
                <input
                  type="text"
                  ref={registerNameEnRef}
                  placeholder="e.g. John Smith"
                  onKeyDown={(e) => { if (e.key === 'Enter') registerNameZhRef.current?.focus(); }}
                />
              </div>
              <div className="login-field">
                <label>中文姓名</label>
                <input
                  type="text"
                  ref={registerNameZhRef}
                  placeholder="e.g. 王小明"
                  onKeyDown={(e) => { if (e.key === 'Enter') registerPasswordRef.current?.focus(); }}
                />
              </div>
              <ClubSelect
                selectRef={registerClubRef}
                required={method === 'email'}
                clubs={clubs}
                style={{ width: '100%', padding: '9px 11px', border: '1px solid #ccc', borderRadius: 6, fontSize: 13, background: '#fff' }}
              />
              {method === 'admin' && <div className="login-field">
                <label>密碼（至少 6 字元）</label>
                <input
                  type="password"
                  ref={registerPasswordRef}
                  placeholder="請輸入密碼"
                  onKeyDown={(e) => { if (e.key === 'Enter') doRegister(); }}
                />
              </div>}
              <div className="login-error">{registerError}</div>
              <button className="btn-login-submit" disabled={registerBusy} onClick={doRegister}>
                {registerBusy ? (<><span className="spinner" />處理中...</>) : method === 'email' ? '寄送驗證信' : '提交申請'}
              </button>
              {msEnabled && (
                <>
                  <div className="login-divider">或</div>
                  <MicrosoftButton label="使用 Microsoft 帳號申請" />
                </>
              )}
            </div>
          )}
        </div>
      )}
      </>)}
    </div>
  );
}
