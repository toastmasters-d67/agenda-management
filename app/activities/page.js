'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiJson } from '@/lib/api';
import { COMMAND_OPEN, COMMAND_STATUS, DRAW_PROBLEM, badgeError } from '@/lib/badges';
import { usePageAuth } from '@/lib/usePageAuth';
import Sidebar from '@/components/Sidebar';
import SearchableSelect from '@/components/SearchableSelect';
import '../machines/machines.css';
import './activities.css';

// 活動抽人 — an activity's groups and participants, check-in, and the draw that
// lights up one random participant's MQTT name badge. Club admins and above.
// An activity without a club (clubId null) is open to every club; system admins only.
const STATUS = { DRAFT: '尚未開始', ACTIVE: '進行中', FINISHED: '已結束' };
const STATUS_CLASS = { DRAFT: 'pending', ACTIVE: 'active', FINISHED: 'retired' };
const personName = (p) => [p.nameZh, p.nameEn].filter(Boolean).join(' ') || p.username;

// Groups in tree order, each with its depth and the ids of itself and everything below.
function groupTree(groups) {
  const out = [];
  const walk = (parentId, depth) => groups.filter((g) => g.parentId === parentId).flatMap((g) => {
    const row = { ...g, depth };
    out.push(row);
    row.ids = [g.groupId, ...walk(g.groupId, depth + 1)];
    return row.ids;
  });
  walk(null, 0);
  return out;
}
const indent = (g) => `${'　'.repeat(g.depth)}${g.name}`;

export default function ActivitiesPage() {
  const user = usePageAuth({ admin: true });
  const isSystem = user?.role === 'system_admin';
  const [clubs, setClubs] = useState([]);
  const [clubId, setClubId] = useState('');
  const [list, setList] = useState(null);
  const [openId, setOpenId] = useState(null);
  const [newName, setNewName] = useState('');
  const [error, setError] = useState('');

  const loadList = useCallback(async () => {
    setList(await apiJson(`/activities${clubId ? `?club_id=${clubId}` : ''}`));
  }, [clubId]);

  useEffect(() => {
    if (!user) return;
    loadList().then(() => setError(''), (e) => { setList([]); setError(e.message); });
  }, [user, loadList]);
  useEffect(() => { if (isSystem) apiJson('/clubs').then(setClubs, () => {}); }, [isSystem]);

  async function create(e) {
    e.preventDefault();
    try {
      const { activityId } = await apiJson('/activities', {
        method: 'POST', body: { name: newName, club_id: isSystem ? Number(clubId) || null : null },
      });
      setNewName('');
      setError('');
      setOpenId(activityId);
    } catch (err) { setError(err.message); }
  }

  function back() {
    setOpenId(null);
    loadList().catch((e) => setError(e.message));
  }

  return (
    <>
      <Sidebar active="activities" />
      <div className="main-area">
        <header className="topbar"><div className="topbar-title">活動抽人</div></header>
        <div className="content">
          {openId ? <Activity key={openId} id={openId} isSystem={isSystem} onBack={back} /> : (
            <>
              {isSystem && (
                <div className="picker-card">
                  <span className="picker-label">分會</span>
                  <SearchableSelect key={clubs.length} defaultValue={clubId} className="picker-select" placeholder="輸入分會名稱搜尋…"
                                    emptyText="找不到符合的分會" onChange={(e) => setClubId(e.target.value)}>
                    <option value="">— 全部分會 —</option>
                    {clubs.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                  </SearchableSelect>
                </div>
              )}
              <form className="act-bar" onSubmit={create}>
                <input className="search-input" value={newName} maxLength={100} required placeholder="新活動名稱，例如 一月聯合例會"
                       aria-label="新活動名稱" onChange={(e) => setNewName(e.target.value)} />
                <button className="btn-add">{isSystem && !clubId ? '新增跨分會活動' : '新增活動'}</button>
              </form>
              {isSystem && <div className="act-hint">{clubId ? '這個分會的活動：只有該分會的會員能加入，分會管理員也能管理。' : '沒有選分會：各分會的會員都能加入，由系統管理員管理。要建立單一分會的活動，請先在上面選分會。'}</div>}
              <div className="form-msg is-error" role="alert">{error}</div>
              <div className="table-card">
                {!list ? <div className="loading-spinner"><div className="spinner" /></div>
                  : !list.length ? <div className="table-empty">還沒有活動。先在上面新增一個，再加入參加者。</div> : (
                    <div className="machine-table-wrap">
                      <table className="machine-list">
                        <thead><tr><th>活動</th><th>狀態</th><th>報到</th><th /></tr></thead>
                        <tbody>
                          {list.map((a) => (
                            <tr key={a.activityId}>
                              <td><div className="mc-name-zh">{a.name}</div>{isSystem && !clubId && <div className="mc-name-en">{a.clubName || '跨分會'}</div>}</td>
                              <td><span className={`status-badge ${STATUS_CLASS[a.status]}`}>{STATUS[a.status]}</span></td>
                              <td>{a.checkedIn} / {a.participants} 人</td>
                              <td className="td-actions"><button className="btn-edit-row" onClick={() => setOpenId(a.activityId)}>開啟</button></td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
              </div>
            </>
          )}
        </div>
      </div>
    </>
  );
}

function Activity({ id, isSystem, onBack }) {
  const [act, setAct] = useState(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState('');
  const [adding, setAdding] = useState(false);
  const path = `/activities/${id}`;

  const load = useCallback(async () => setAct(await apiJson(path)), [path]);
  const waiting = act?.commands.some((c) => COMMAND_OPEN.includes(c.status));
  useEffect(() => {
    load().catch((e) => setError(e.message));
    const t = setInterval(() => load().catch(() => {}), waiting ? 1000 : 5000);
    return () => clearInterval(t);
  }, [load, waiting]);

  // Runs a change, then shows the result; false if it was refused.
  async function change(sub, method, body) {
    try {
      await apiJson(path + sub, { method, body });
      setError('');
      await load();
      return true;
    } catch (e) {
      setError(e.message);
      await load().catch(() => {});
      return false;
    }
  }

  const tree = useMemo(() => groupTree(act?.groups || []), [act]);
  if (!act) return error ? <div className="table-empty">{error}</div> : <div className="loading-spinner"><div className="spinner" /></div>;

  const finished = act.status === 'FINISHED';
  const q = filter.trim().toLowerCase();
  const shown = act.participants.filter((p) => !q || `${personName(p)} ${p.username} ${act.clubId ? '' : p.clubNames}`.toLowerCase().includes(q));
  const ids = (list) => list.map((p) => p.participantId);
  const notIn = shown.filter((p) => !p.checkedInAt);

  async function rename() {
    const name = prompt('活動名稱', act.name);
    if (name?.trim()) await change('', 'PUT', { name });
  }
  async function remove() {
    if (!confirm(`確定要刪除「${act.name}」嗎？\n參加者、分組和抽選紀錄都會刪除，無法復原。`)) return;
    try { await apiJson(path, { method: 'DELETE' }); onBack(); } catch (e) { setError(e.message); }
  }
  async function addGroup(parentId) {
    const name = prompt(parentId ? '子組別名稱' : '組別名稱');
    if (name?.trim()) await change('/groups', 'POST', { name, parentId });
  }

  return (
    <>
      <div className="act-head">
        <button className="btn-lifecycle" onClick={onBack}>← 所有活動</button>
        <h2>{act.name}</h2>
        <span className={`status-badge ${STATUS_CLASS[act.status]}`}>{STATUS[act.status]}</span>
        {!act.clubId && <span className="mc-muted">跨分會</span>}
        <span className="act-spacer" />
        {act.status !== 'ACTIVE' && <button className="btn-add" onClick={() => change('', 'PUT', { status: 'ACTIVE' })}>{finished ? '重新開始' : '開始活動'}</button>}
        {act.status === 'ACTIVE' && <button className="btn-lifecycle" onClick={() => change('', 'PUT', { status: 'FINISHED' })}>結束活動</button>}
        <button className="btn-lifecycle" onClick={rename}>改名</button>
        <button className="btn-lifecycle danger" onClick={remove}>刪除</button>
      </div>
      <div className="form-msg is-error" role="alert">{error}</div>

      <div className="act-layout">
        <div className="table-card">
          <div className="table-header">
            <div className="table-header-left">
              <span className="table-title">參加者</span>
              <span className="badge-count">報到 {act.participants.filter((p) => p.checkedInAt).length} / {act.participants.length}</span>
            </div>
            {!finished && (
              <div className="lifecycle-row">
                {notIn.length > 0 && <button className="btn-lifecycle" onClick={() => change('/participants', 'PUT', { participantIds: ids(notIn), checkedIn: true })}>{q ? '搜尋結果全部報到' : '全部報到'}</button>}
                <button className="btn-edit-row" onClick={() => setAdding(true)}>加入會員</button>
              </div>
            )}
          </div>
          <div className="search-wrap"><input className="search-input" value={filter} placeholder={act.clubId ? '搜尋姓名或帳號…' : '搜尋姓名、帳號或分會…'} aria-label="搜尋參加者" onChange={(e) => setFilter(e.target.value)} /></div>
          {!shown.length ? <div className="table-empty">{act.participants.length ? '沒有符合的人' : '還沒有參加者，按「加入會員」開始'}</div> : (
            <div className="machine-table-wrap">
              <table className="machine-list">
                <thead><tr><th>報到</th><th>姓名</th><th>組別</th><th>名牌</th><th /></tr></thead>
                <tbody>
                  {shown.map((p) => (
                    <tr key={p.participantId}>
                      <td><input type="checkbox" className="act-check" aria-label={`${personName(p)} 報到`} checked={!!p.checkedInAt} disabled={finished}
                                 onChange={(e) => change('/participants', 'PUT', { participantIds: [p.participantId], checkedIn: e.target.checked })} /></td>
                      <td><div className="mc-name-zh">{personName(p)}</div><div className="mc-username">@{p.username}</div>{!act.clubId && <div className="mc-muted">{p.clubNames}</div>}</td>
                      <td>
                        <select className="act-select" value={p.groupId || ''} disabled={finished} aria-label={`${personName(p)} 的組別`}
                                onChange={(e) => change('/participants', 'PUT', { participantIds: [p.participantId], groupId: e.target.value || null })}>
                          <option value="">—</option>
                          {tree.map((g) => <option key={g.groupId} value={g.groupId}>{indent(g)}</option>)}
                        </select>
                      </td>
                      <td>{p.badge && <div>{p.badge}</div>}
                        <div className={`mc-delivery ${p.problem ? 'wait' : 'ok'}`}>{p.problem ? DRAW_PROBLEM[p.problem] : '可以抽'}</div></td>
                      <td className="td-actions">{!finished && <button className="btn-del-row" aria-label={`移除 ${personName(p)}`}
                                onClick={() => confirm(`把 ${personName(p)} 移出這個活動？`) && change(`/participants/${p.participantId}`, 'DELETE')}>✕</button>}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="act-side">
          <Draw act={act} tree={tree} reload={load} />
          <div className="table-card">
            <div className="table-header"><span className="table-title">組別</span>
              {!finished && <button className="btn-edit-row" onClick={() => addGroup(null)}>新增組別</button>}</div>
            {!tree.length ? <div className="act-note">不分組也可以抽。要只抽某一組時，再新增組別。</div> : (
              <ul className="act-groups">
                {tree.map((g) => (
                  <li key={g.groupId} style={{ paddingLeft: 20 + g.depth * 18 }}>
                    <span>{g.name}</span>
                    <span className="mc-muted">{act.participants.filter((p) => g.ids.includes(p.groupId)).length} 人</span>
                    {!finished && <>
                      <button className="badge-link" onClick={() => addGroup(g.groupId)}>加子組</button>
                      <button className="badge-link" onClick={() => { const n = prompt('組別名稱', g.name); if (n?.trim()) change(`/groups/${g.groupId}`, 'PUT', { name: n }); }}>改名</button>
                      <button className="badge-link" onClick={() => confirm(`刪除「${g.name}」？子組別會一起刪除，組員會留在活動裡。`) && change(`/groups/${g.groupId}`, 'DELETE')}>刪除</button>
                    </>}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      </div>
      {adding && <AddMembers act={act} tree={tree} isSystem={isSystem} onClose={() => setAdding(false)}
                             onAdd={(body) => change('/participants', 'POST', body)} />}
    </>
  );
}

function Draw({ act, tree, reload }) {
  const [groupId, setGroupId] = useState('');
  const [seconds, setSeconds] = useState(10);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  // An answer that never came may still have drawn someone: repeating with the
  // same requestId gets that pick back instead of drawing again.
  const retry = useRef(null);

  const group = tree.find((g) => g.groupId === groupId);
  const pool = act.participants.filter((p) => !p.problem && (!group || group.ids.includes(p.groupId)));
  // PENDING never reached the badge: pressing again sends it once more.
  const open = act.commands.some((c) => c.status === 'MESSAGE_SENT' || c.status === 'ACCEPTED');

  async function draw() {
    const key = `${groupId}|${seconds}`;
    if (retry.current?.key !== key) retry.current = { key, id: crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}` };
    setBusy(true);
    setError('');
    try {
      await apiJson('/command', {
        method: 'POST',
        body: {
          requestId: retry.current.id, activityId: act.activityId, groupId: groupId || null,
          commandType: 'HIGHLIGHT_BADGE', parameters: { durationMs: seconds * 1000, intervalMs: 250 },
        },
      });
      retry.current = null;
    } catch (e) {
      if (e.status && e.status < 500) retry.current = null;
      setError(retry.current ? `${e.message}（再按一次會沿用同一位）` : e.message);
    } finally {
      await reload().catch(() => {});
      setBusy(false);
    }
  }

  return (
    <div className="table-card act-draw">
      <span className="table-title">抽一位，讓他的名牌亮起來</span>
      <div className="act-draw-row">
        <label>範圍
          <select className="act-select" value={groupId} onChange={(e) => setGroupId(e.target.value)}>
            <option value="">全部參加者</option>
            {tree.map((g) => <option key={g.groupId} value={g.groupId}>{indent(g)}</option>)}
          </select>
        </label>
        <label>亮幾秒
          <select className="act-select" value={seconds} onChange={(e) => setSeconds(Number(e.target.value))}>
            {[5, 10, 20, 30].map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </label>
      </div>
      <button className="btn-add act-draw-btn" onClick={draw} disabled={busy || open || act.status !== 'ACTIVE' || !pool.length}>
        {busy ? '抽選中…' : open ? '等名牌回報…' : '抽一位'}
      </button>
      <div className="act-note">{act.status !== 'ACTIVE' ? '活動開始後才能抽。' : `目前有 ${pool.length} 人可以抽：已報到、名牌在線，而且已顯示本人資料。`}</div>
      <div className="form-msg is-error" role="alert">{error}</div>
      <ol className="act-history" aria-live="polite">
        {act.commands.map((c, i) => (
          <li key={c.commandId} className={i === 0 ? 'latest' : ''}>
            <span className="act-picked">{c.name}</span>
            <span className={`mc-delivery ${COMMAND_STATUS[c.status][1]}`}>{COMMAND_STATUS[c.status][0]}{c.errorCode && `：${badgeError(c.errorCode)}`}</span>
            <span className="mc-muted">{c.groupName && `${c.groupName}・`}{new Date(c.createdAt).toLocaleTimeString('zh-TW', { hour12: false })}</span>
          </li>
        ))}
      </ol>
    </div>
  );
}

function AddMembers({ act, tree, isSystem, onClose, onAdd }) {
  const [members, setMembers] = useState(null);
  const [picked, setPicked] = useState(new Set());
  const [groupId, setGroupId] = useState('');
  const [club, setClub] = useState('');
  const [filter, setFilter] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    apiJson(`/users${isSystem && act.clubId ? `?club_id=${act.clubId}` : ''}`)
      .then((all) => setMembers(all.filter((u) => (u.status || 'active') === 'active' && u.memberships.length)), (e) => setError(e.message));
  }, [isSystem, act.clubId]);

  const already = new Set(act.participants.map((p) => p.username));
  const q = filter.trim().toLowerCase();
  const clubsOf = (u) => (act.clubId ? '' : u.memberships.map((m) => m.clubName).join('、'));
  const clubs = act.clubId ? [] : [...new Map((members || []).flatMap((u) => u.memberships).map((m) => [m.clubId, m.clubName]))].sort((a, b) => a[1].localeCompare(b[1]));
  const shown = (members || []).filter((u) => !already.has(u.username) && (!club || u.memberships.some((m) => String(m.clubId) === club))
    && (!q || `${personName(u)} ${u.username} ${clubsOf(u)}`.toLowerCase().includes(q)));
  const allShown = shown.length > 0 && shown.every((u) => picked.has(u.username));
  const toggle = (names, on) => {
    const next = new Set(picked);
    names.forEach((n) => (on ? next.add(n) : next.delete(n)));
    setPicked(next);
  };

  return (
    <div className="modal-overlay open" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="modal" role="dialog" aria-label="加入會員">
        <div className="modal-header"><h3>加入會員</h3><button className="modal-close" onClick={onClose} aria-label="關閉">✕</button></div>
        {!act.clubId && (
          <div className="modal-field"><label htmlFor="addClub">分會</label>
            <select id="addClub" value={club} onChange={(e) => setClub(e.target.value)}>
              <option value="">全部分會</option>
              {clubs.map(([cid, name]) => <option key={cid} value={cid}>{name}</option>)}
            </select>
          </div>
        )}
        <div className="modal-field"><input type="text" placeholder="搜尋姓名或帳號…" aria-label="搜尋會員" value={filter} onChange={(e) => setFilter(e.target.value)} /></div>
        <div className="act-members">
          {!members && !error && <div className="loading-spinner"><div className="spinner" /></div>}
          {members && !shown.length && <div className="act-note">沒有可以加入的會員</div>}
          {shown.length > 0 && <label><input type="checkbox" checked={allShown} onChange={(e) => toggle(shown.map((u) => u.username), e.target.checked)} />全選（{shown.length} 人）</label>}
          {shown.map((u) => (
            <label key={u.username}><input type="checkbox" checked={picked.has(u.username)} onChange={(e) => toggle([u.username], e.target.checked)} />{personName(u)}<span className="mc-username">@{u.username}</span>{!act.clubId && <span className="mc-muted act-club">{clubsOf(u)}</span>}</label>
          ))}
        </div>
        {tree.length > 0 && (
          <div className="modal-field"><label htmlFor="addGroup">加到組別（選填）</label>
            <select id="addGroup" value={groupId} onChange={(e) => setGroupId(e.target.value)}>
              <option value="">不分組</option>
              {tree.map((g) => <option key={g.groupId} value={g.groupId}>{indent(g)}</option>)}
            </select>
          </div>
        )}
        <div className="form-msg is-error">{error}</div>
        <div className="modal-actions">
          <button className="btn-modal-cancel" onClick={onClose}>取消</button>
          <button className="btn-modal-save" disabled={!picked.size} onClick={async () => { await onAdd({ usernames: [...picked], groupId: groupId || null }); onClose(); }}>加入 {picked.size} 人</button>
        </div>
      </div>
    </div>
  );
}
