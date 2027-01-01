// Wording and small rules for MQTT name badges, shared by the 機台管理, 我的名牌
// and 活動抽人 pages.

// status → [text, tone]
export const PROFILE_STATUS = {
  PENDING: ['等待送出', 'wait'],
  MESSAGE_SENT: ['已送出，等名牌確認', 'wait'],
  APPLIED: ['名牌已顯示', 'ok'],
  FAILED: ['名牌沒有確認更新', 'bad'],
};

export const REGISTRATION_STATUS = {
  PENDING: '註冊中', MESSAGE_SENT: '註冊中，等名牌確認', REGISTERED: '已完成', FAILED: '沒有完成',
};

export const COMMAND_STATUS = {
  PENDING: ['尚未送達', 'wait'],
  MESSAGE_SENT: ['已送出', 'wait'],
  ACCEPTED: ['名牌亮燈中', 'wait'],
  SUCCEEDED: ['已亮燈', 'ok'],
  FAILED: ['沒有亮燈', 'bad'],
  EXPIRED: ['名牌太晚收到，沒有亮燈', 'bad'],
  TIMED_OUT: ['名牌沒有回報結果', 'bad'],
};
export const COMMAND_OPEN = ['PENDING', 'MESSAGE_SENT', 'ACCEPTED'];

// Why someone would not be drawn.
export const DRAW_PROBLEM = {
  NOT_CHECKED_IN: '未報到', NO_BADGE: '沒有名牌', BADGE_SUSPENDED: '名牌停用中', NOT_REGISTERED: '名牌未完成註冊',
  OFFLINE: '名牌離線', PROFILE_NOT_SHOWN: '名牌尚未顯示本人資料',
};

const ERRORS = {
  ACK_TIMEOUT: '名牌沒有在時間內回應，可能關機或離線', SUPERSEDED: '已被新的更新取代',
  MQTT_REJECTED: 'MQTT 伺服器拒絕', MQTT_NO_SUBSCRIBERS: '名牌沒有連線', MQTT_UNAVAILABLE: '連不上 MQTT 伺服器',
  MQTT_PUBACK_TIMEOUT: 'MQTT 伺服器沒有回應', NOT_DELIVERED: '沒有送達', ASSIGNMENT_CHANGED: '名牌已換人',
  SUSPENDED: '名牌已停用', RETIRED: '名牌已除役', NVS_WRITE_FAILED: '名牌儲存失敗',
};
export const badgeError = (code) => (code ? ERRORS[code] || `名牌回報 ${code}` : '');

// MQTT badges say how long their silence may last; the others read their
// content about once a minute, so a few missed reads is offline.
export function isBadgeOnline(m) {
  return !!m.lastSeenAt && Date.now() - new Date(m.lastSeenAt).getTime() < (m.onlineSeconds || 180) * 1000;
}

// Battery and Wi-Fi as last reported. What a badge cannot measure is left out,
// never shown as 0.
export function reportText({ report = {} }) {
  const parts = [];
  if (report.batteryPercent !== undefined) parts.push(`電量 ${report.batteryPercent}%`);
  if (report.charging) parts.push('充電中');
  if (report.wifiRssiDbm !== undefined) parts.push(`Wi-Fi ${report.wifiRssiDbm} dBm`);
  return parts.join('・');
}
