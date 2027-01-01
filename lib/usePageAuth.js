'use client';
import { useEffect, useState } from 'react';
import { apiJson } from './api';
import { setAuth, clearAuth, canWrite } from './auth';
import { withBase } from './basePath';

// Checks the login when a page opens and fills in the sidebar's user box.
// Returns the verified user, or null until then (or while leaving the page).
export function usePageAuth({ admin = false } = {}) {
  const [user, setUser] = useState(null);
  useEffect(() => {
    let gone = false;
    (async () => {
      let data;
      try {
        data = await apiJson('/auth/verify');
      } catch {
        clearAuth();
        location.href = withBase('/login');
        return;
      }
      if (gone) return;
      setAuth(data.username, data.role, data.club_id, data.must_change_pw, data.memberships);
      if (data.must_change_pw) { location.href = withBase('/change-password'); return; }
      if (admin && !canWrite()) { location.href = withBase('/home'); return; }
      document.getElementById('navUser').textContent = data.username;
      document.getElementById('userAvatar').textContent = data.username.slice(0, 1).toUpperCase();
      setUser(data);
    })();
    return () => { gone = true; };
  }, [admin]);
  return user;
}
