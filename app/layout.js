import './globals.css';
import { withBase } from '@/lib/basePath';

export const metadata = {
  title: '分會管理平台',
  // Under /media so middleware.js serves it on the login page too.
  icons: { icon: withBase('/media/favicon.png'), apple: withBase('/media/favicon.png') },
};

export default function RootLayout({ children }) {
  return (
    <html lang="zh-TW">
      <body>{children}</body>
    </html>
  );
}
