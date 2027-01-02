'use client';

import { useEffect, useState } from 'react';
import { logout, getMemberships, getClubId, getRole, switchClub } from '@/lib/auth';
import SearchableSelect from '@/components/SearchableSelect';
import './sidebar.css';
import { withBase } from '@/lib/basePath';

const NAV_ITEMS = [
  {
    key: 'home', href: '/home', label: '議程管理', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/></svg>,
  },
  {
    key: 'roles', href: '/roles', label: '角色安排', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" y1="10" x2="21" y2="10"/><line x1="9" y1="10" x2="9" y2="20"/></svg>,
  },
  {
    key: 'social', href: '/social', label: '社群發文', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 11l18-8-8 18-2-7-8-3z"/></svg>,
  },
  {
    key: 'email', href: '/email', label: 'Email 行銷', systemAdminOnly: false, clubAdminOnly: true,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/></svg>,
  },
  {
    key: 'member', href: '/member', label: '會員管理', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>,
  },
  {
    key: 'badge', href: '/badge', label: '我的名牌', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="7" width="18" height="14" rx="2"/><path d="M9 7V3h6v4"/><circle cx="9" cy="13" r="2"/><path d="M6 18c0-1.5 1.3-2 3-2s3 .5 3 2"/><line x1="15" y1="13" x2="18" y2="13"/><line x1="15" y1="17" x2="18" y2="17"/></svg>,
  },
  {
    key: 'activities', href: '/activities', label: '活動抽人', systemAdminOnly: false, clubAdminOnly: true,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M9 18h6"/><path d="M10 22h4"/><path d="M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.4 1 2.3h6c0-.9.4-1.8 1-2.3A7 7 0 0 0 12 2z"/></svg>,
  },
  {
    key: 'machines', href: '/machines', label: '機台管理', systemAdminOnly: false, clubAdminOnly: true,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="4" y="6" width="16" height="14" rx="2"/><path d="M9 6V4h6v2"/><line x1="8" y1="12" x2="16" y2="12"/><line x1="8" y1="16" x2="13" y2="16"/></svg>,
  },
  {
    key: 'club', href: '/club', label: '分會管理', systemAdminOnly: false, clubAdminOnly: true,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></svg>,
  },
  {
    key: 'pathways', href: '/pathways', label: 'Pathways 路徑管理', systemAdminOnly: true,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="6" cy="19" r="2"/><circle cx="18" cy="5" r="2"/><path d="M8 19h8a4 4 0 0 0 0-8H8a4 4 0 0 1 0-8h8"/></svg>,
  },
  {
    key: 'mcp', href: '/mcp', label: 'AI 助理串接', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M9 2v6M15 2v6M6 8h12v4a6 6 0 0 1-12 0V8zM12 18v4"/></svg>,
  },
  {
    key: 'settings', href: '/settings', label: '設定', systemAdminOnly: false,
    icon: <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.6 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.6a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>,
  },
];

const ROLE_LABEL = { system_admin: '系統管理員', club_admin: '分會管理員', club_member: '一般會員' };

// Same rule applyRoleUI() applies to .system-admin-only / .write-action.
// `role` is '' until the component has read localStorage: restricted items
// stay hidden for that first render.
function navItemAllowed(item, role) {
  if (item.systemAdminOnly) return role === 'system_admin';
  if (item.clubAdminOnly) return role === 'system_admin' || role === 'club_admin';
  return true;
}

// Current club + the role there, re-read whenever setAuth() runs (each page
// calls it once /auth/verify answers — after this component has mounted).
function useAuthState() {
  const [state, setState] = useState({ memberships: [], clubId: null, role: '' });
  useEffect(() => {
    const load = () => setState({ memberships: getMemberships(), clubId: getClubId(), role: getRole() });
    load();
    window.addEventListener('auth-changed', load);
    return () => window.removeEventListener('auth-changed', load);
  }, []);
  return state;
}

// A member of several clubs acts in one at a time; this picks which. System
// admins act everywhere and choose a club on each page, so they get none.
function ClubSwitcher({ memberships, clubId, role }) {
  if (role === 'system_admin' || memberships.length < 2) return null;
  return (
    <div className="club-switcher">
      <div className="nav-section-label">目前分會</div>
      <SearchableSelect key={clubId ?? 'none'} defaultValue={clubId != null ? String(clubId) : ''}
                        className="club-switch-input"
                        onChange={(e) => { if (e.target.value) switchClub(e.target.value); }}
                        placeholder="輸入分會名稱搜尋…" emptyText="找不到符合的分會">
        {memberships.map((m) => (
          <option key={m.clubId} value={m.clubId}>{m.clubName}</option>
        ))}
      </SearchableSelect>
    </div>
  );
}

function toggleSidebar() {
  const sidebar = document.getElementById('sidebar');
  const backdrop = document.getElementById('sidebarBackdrop');
  const tab = document.getElementById('sidebarToggleTab');
  const open = sidebar.classList.toggle('sidebar-open');
  backdrop.classList.toggle('visible', open);
  tab.classList.toggle('open', open);
}

// `active`: one of NAV_ITEMS[].key — which nav item to highlight.
// `navOverrides`: optional { [key]: () => void } — when a nav item's key has
// an override, clicking it runs the handler instead of a plain navigation.
export default function Sidebar({ active, navOverrides = {} }) {
  const auth = useAuthState();
  const current = auth.memberships.find((m) => m.clubId === auth.clubId);
  // With the switcher showing the club, the line under the name is just the role.
  const switching = auth.role !== 'system_admin' && auth.memberships.length > 1;
  return (
    <>
      <div className="sidebar-backdrop" id="sidebarBackdrop" onClick={toggleSidebar}></div>
      <div className="sidebar-toggle-tab" id="sidebarToggleTab" onClick={toggleSidebar}>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><polyline points="9 18 15 12 9 6"/></svg>
      </div>
      <aside className="sidebar" id="sidebar">
        <div className="sidebar-brand">
          <img src={withBase('/media/toastmasters_logo.png')} className="sidebar-brand-logo" alt="TM Logo" />
          <div className="sidebar-brand-text">
            <div className="sidebar-brand-name">分會管理平台</div>
            <div className="sidebar-brand-sub">Club Management</div>
          </div>
        </div>

        <ClubSwitcher {...auth} />

        <nav className="sidebar-nav">
          <div className="nav-section-label">主選單</div>
          {/* Restricted items follow the role remembered from the last
              /auth/verify (localStorage), so they show at once instead of
              after this page's own verify round trip; when that answers,
              setAuth() → auth-changed corrects them. Only the menu — every
              page and API checks the role itself. */}
          {NAV_ITEMS.map((item) => (
            <a
              key={item.key}
              className={`nav-item ${item.key === active ? 'active' : ''}`}
              href={withBase(item.href)}
              onClick={navOverrides[item.key] ? (e) => { e.preventDefault(); navOverrides[item.key](); } : undefined}
              style={navItemAllowed(item, auth.role) ? undefined : { display: 'none' }}
            >
              {item.icon}
              <span>{item.label}</span>
            </a>
          ))}
        </nav>

        <div className="sidebar-footer">
          <div className="sidebar-user">
            <div className="user-avatar" id="userAvatar">—</div>
            <div className="user-info">
              <div className="user-name" id="navUser">—</div>
              <div className="user-role">
                {auth.role === 'system_admin' ? ROLE_LABEL.system_admin
                  : switching ? ROLE_LABEL[auth.role]
                  : [current?.clubName, ROLE_LABEL[auth.role]].filter(Boolean).join('・') || '成員'}
              </div>
            </div>
            <button className="btn-changepw-sidebar" onClick={() => { location.href = withBase('/change-password'); }} title="變更密碼">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/></svg>
            </button>
            <button className="btn-logout-sidebar" onClick={logout} title="登出">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>
            </button>
          </div>
        </div>
      </aside>
    </>
  );
}
