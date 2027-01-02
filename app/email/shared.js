// What the email pages share.
export const STATUS = {
  draft: ['草稿', 'pending'], scheduled: ['已排程', 'email-scheduled'], sending: ['寄送中', 'email-sending'],
  paused: ['已暫停', 'disabled'], sent: ['已寄出', 'active'], cancelled: ['已停止', 'retired'],
};
export const when = (iso) => (iso ? new Date(iso).toLocaleString('zh-TW', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false }) : '');
// The club's meetings, latest first.
export const agendasPath = (clubId) => `/agendas?club_id=${clubId}&order=date&limit=50`;
export const agendaName = (a) => [a.meetingDate, a.meetingTheme].filter(Boolean).join('｜') || `議程 #${a.id}`;
