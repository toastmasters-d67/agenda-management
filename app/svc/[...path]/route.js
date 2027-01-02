import { NextResponse } from 'next/server';
import { backendUrl } from '../_backend';
import { COOKIE_PATH } from '@/lib/basePath';

// Generic authenticated proxy: browser calls /svc/<path>, we read the
// httpOnly auth_token cookie server-side, attach it as a Bearer header,
// and forward to the (untouched) FastAPI backend at /api/<path>.
async function proxy(request, { params }) {
  const token = request.cookies.get('auth_token')?.value;
  const { path } = await params;   // a Promise since Next 15
  const url = backendUrl(request, path.join('/'), request.nextUrl.search);

  const headers = {};
  const contentType = request.headers.get('content-type');
  if (contentType) headers['content-type'] = contentType;
  if (token) headers['authorization'] = `Bearer ${token}`;
  // The club the user is acting in (sidebar club switcher). The API only
  // honours it for a club the user actually belongs to.
  const activeClub = request.cookies.get('active_club')?.value;
  if (activeClub && /^\d+$/.test(activeClub)) headers['x-active-club'] = activeClub;

  const hasBody = !['GET', 'HEAD'].includes(request.method);

  const res = await fetch(url, {
    method: request.method,
    headers,
    body: hasBody ? await request.text() : undefined,
    cache: 'no-store',
  });

  const buffer = await res.arrayBuffer();
  const response = new NextResponse(buffer, {
    status: res.status,
    headers: {
      'content-type': res.headers.get('content-type') || 'application/octet-stream',
      'cache-control': res.headers.get('cache-control') || 'no-store',
    },
  });
  // A login the API no longer accepts (password reset elsewhere, account gone)
  // still looks valid to the middleware, which would bounce /login to /home
  // and back for ever.
  if (token && res.status === 401 && path.join('/') === 'auth/verify') {
    response.cookies.set('auth_token', '', { path: COOKIE_PATH, maxAge: 0 });
  }
  return response;
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const DELETE = proxy;
export const PATCH = proxy;
