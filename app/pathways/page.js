'use client';

import { useEffect, useState } from 'react';
import { apiJson } from '@/lib/api';
import { setAuth, clearAuth, applyRoleUI, isSystemAdmin } from '@/lib/auth';
import { LEVELS, SERIES, seriesLabel, loadPathways, getPathwayCatalog, setPathwayCatalog } from '@/lib/pathways';
import Sidebar from '@/components/Sidebar';
import './pathways.css';
import { withBase } from '@/lib/basePath';

// ================================================================
// Pathways 路徑管理 — edit the catalog behind the Pathways dropdowns
// ================================================================
// Same imperative-DOM style as the other pages (see app/roles/page.js for the
// rationale). The whole catalog is edited as one local draft and saved in one
// PUT /api/pathways, which replaces it atomically on the server.
//
// Inside the draft, lists reference projects by a stable key (`k`), not by
// name: renaming a project is then a one-field edit, and a half-typed name that
// momentarily equals another project's can't merge the two. Keys are turned
// back into English names only when saving.

// draft: { projects:[{k,id,en,zh,series,…}], paths:[{code,en,zh,legacy,isNew,required:{lvl:[k]}}],
//          electives:{lvl:[k]}, education:{lvl:[k]}, roles:{lvl:[{k,times,en,zh}]} }
// A role requirement's options are edited as one line per language, split on
// "/" when saving: `Timer / Ah-Counter` ↔ `計時員 / 贅字記錄員`.
let draft    = null;
let baseline = '';     // JSON of the draft as last loaded/saved
let tab      = 'paths';
let selected = null;   // the path open in the editor (a draft object — a new path has no code yet)
let search   = '';
let kindFilter = 'all';   // 專案 tab: all | project | education
let nextKey  = 1;
let toastTimer = null;

let setSaveDisabled = null;   // React bridges (see the note in app/roles/page.js)
let setSaveLabel    = null;

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function toast(msg, isError = false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className   = 'toast visible' + (isError ? ' error' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 3600);
}

// ---------------------------------------------------------------- draft
function toDraft(cat) {
  const keyOf = new Map();
  const projects = cat.projects.map((p) => {
    const k = `p${nextKey++}`;
    keyOf.set(p.en, k);
    return { k, id: p.id, en: p.en, zh: p.zh, duration: p.duration || '',
             objectives: p.objectives || '', objectivesEn: p.objectivesEn || '', series: p.series || '' };
  });
  const keys = (names) => (names || []).map((n) => keyOf.get(n)).filter(Boolean);
  const levels = (obj) => Object.fromEntries(LEVELS.map((l) => [l, keys(obj?.[String(l)])]));
  return {
    projects,
    paths: cat.paths.map((p) => ({ code: p.code, en: p.en, zh: p.zh, legacy: !!p.legacy, required: levels(p.required) })),
    electives: levels(cat.electives),
    education: levels(cat.education),
    roles: Object.fromEntries(LEVELS.map((l) => [l, (cat.roles?.[String(l)] || []).map((r) => ({
      k: `r${nextKey++}`, times: r.times || 1,
      en: (r.options || []).map((o) => o.en).join(' / '),
      zh: (r.options || []).map((o) => o.zh || '').join(' / ').replace(/^[\s/]+$/, ''),
    }))])),
  };
}

const splitOptions = (s) => String(s || '').split('/').map((x) => x.trim());

/** A role requirement's options, or an error message when the two lines don't pair up. */
function roleOptions(r) {
  const en = splitOptions(r.en);
  const zh = r.zh.trim() ? splitOptions(r.zh) : [];
  if (en.some((x) => !x)) return { error: '有角色的英文名稱是空白的' };
  if (zh.length && zh.length !== en.length) return { error: `「${r.en}」的中文要和英文一樣用 / 分成 ${en.length} 個` };
  return { options: en.map((x, i) => ({ en: x, zh: zh[i] || '' })) };
}

function toPayload() {
  const nameOf = new Map(draft.projects.map((p) => [p.k, p.en.trim()]));
  const levels = (obj) => Object.fromEntries(
    LEVELS.map((l) => [String(l), (obj[l] || []).map((k) => nameOf.get(k))]).filter(([, v]) => v.length));
  return {
    projects: draft.projects.map((p) => ({ id: p.id ?? null, en: p.en.trim(), zh: p.zh.trim(),
                                           duration: p.duration.trim(), objectives: p.objectives.trim(),
                                           objectivesEn: p.objectivesEn.trim(), series: p.series })),
    paths: draft.paths.map((p) => ({ code: p.code.trim().toUpperCase(), en: p.en.trim(), zh: p.zh.trim(), legacy: p.legacy, required: levels(p.required) })),
    electives: levels(draft.electives),
    // Only Education Series presentations can be listed (a project switched
    // back to an ordinary one drops out).
    education: levels(Object.fromEntries(LEVELS.map((l) => [l, draft.education[l].filter((k) => project(k)?.series)]))),
    roles: Object.fromEntries(LEVELS.map((l) => [String(l), draft.roles[l].map((r) => ({
      times: Number(r.times) || 1, options: roleOptions(r).options || [] }))])),
  };
}

function resetDraft() {
  const code = selected?.code;
  draft = toDraft(getPathwayCatalog());
  baseline = JSON.stringify(draft);
  selected = draft.paths.find((p) => p.code === code) || draft.paths[0] || null;
}

const isDirty = () => !!draft && JSON.stringify(draft) !== baseline;

function changed() {
  const n = isDirty();
  setSaveDisabled?.(!n);
  const label = document.getElementById('saveState');
  if (label) {
    label.textContent = n ? '有未儲存的變更' : '已同步';
    label.className = 'save-state' + (n ? ' unsaved' : '');
  }
}

const project = (k) => draft.projects.find((p) => p.k === k);
const projectText = (k) => {
  const p = project(k);
  return p ? `${p.en || '（未命名）'}${p.zh ? `｜${p.zh}` : ''}` : '';
};
const currentPath = () => (draft.paths.includes(selected) ? selected : null);

/** How many lists use a project — shown on the 專案 tab, and asked about before deleting. */
function usage(k) {
  let n = 0;
  draft.paths.forEach((p) => LEVELS.forEach((l) => { if (p.required[l].includes(k)) n++; }));
  LEVELS.forEach((l) => { if (draft.electives[l].includes(k)) n++; });
  LEVELS.forEach((l) => { if (draft.education[l].includes(k)) n++; });
  return n;
}

// ---------------------------------------------------------------- render
function render() {
  document.querySelectorAll('.pw-tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  const body = document.getElementById('pwBody');
  if (!draft) return;
  if (tab === 'paths') body.innerHTML = renderPathsTab();
  else if (tab === 'projects') body.innerHTML = renderProjectsTab();
  else if (tab === 'education') body.innerHTML = renderEducationTab();
  else if (tab === 'roles') body.innerHTML = renderRolesTab();
  else body.innerHTML = renderElectivesTab();
  changed();
}

/**
 * One ordered project list (a path's level, or an elective pool) with
 * reorder / remove buttons and an "add" select of the projects not in it.
 */
function renderList(scope, level, keys, note = '') {
  const tag = (k) => (scope === 'edu' && project(k)?.series
    ? `<span class="pw-badge pw-series">${esc(SERIES.find((s) => s.code === project(k).series)?.zh || '')}</span>` : '');
  const items = keys.map((k, i) => `
    <li class="pw-item">
      <span class="pw-item-name">${tag(k)}${esc(projectText(k))}</span>
      <span class="pw-item-actions">
        <button class="pw-icon" title="上移" ${i === 0 ? 'disabled' : ''} onclick="window.__pwMove('${scope}',${level},${i},-1)">↑</button>
        <button class="pw-icon" title="下移" ${i === keys.length - 1 ? 'disabled' : ''} onclick="window.__pwMove('${scope}',${level},${i},1)">↓</button>
        <button class="pw-icon danger" title="移除" onclick="window.__pwRemove('${scope}',${level},${i})">✕</button>
      </span>
    </li>`).join('');
  // Education lists take only Education Series presentations, grouped by series;
  // path and elective lists take only ordinary projects.
  const free = draft.projects.filter((p) => !keys.includes(p.k));
  const opt = (p) => `<option value="${p.k}">${esc(projectText(p.k))}</option>`;
  const options = scope === 'edu'
    ? SERIES.map((s) => {
      const list = free.filter((p) => p.series === s.code);
      return list.length ? `<optgroup label="${esc(seriesLabel(s.code))}">${list.map(opt).join('')}</optgroup>` : '';
    }).join('')
    : free.filter((p) => !p.series).map(opt).join('');
  return `
    <div class="pw-level">
      <div class="pw-level-head">第 ${level} 級 Level ${level}${note ? `<span class="pw-level-note">${note}</span>` : ''}</div>
      ${keys.length ? `<ol class="pw-list">${items}</ol>` : '<div class="pw-empty">（尚無專案）</div>'}
      <select class="pw-add" onchange="window.__pwAdd('${scope}',${level},this.value)">
        <option value="">${scope === 'edu' ? '＋ 加入簡報…' : '＋ 加入專案…'}</option>${options}
      </select>
    </div>`;
}

function renderPathsTab() {
  const list = draft.paths.map((p, i) => `
    <li class="pw-path${p === selected ? ' active' : ''}" onclick="window.__pwSelect(${i})">
      <span class="pw-path-code">${esc(p.code || '新')}</span>
      <span class="pw-path-name">${esc(p.zh || p.en || '（未命名）')}</span>
      ${p.legacy ? '<span class="pw-badge">已停用</span>' : ''}
    </li>`).join('');

  const p = currentPath();
  const idx = draft.paths.indexOf(p);
  const editor = !p ? '<div class="pw-empty-big">請從左側選擇路徑，或新增一條路徑。</div>' : `
    <div class="pw-editor-head">
      <div class="pw-fields">
        <label>代碼 Code
          <input type="text" maxlength="4" value="${esc(p.code)}" ${p.isNew ? '' : 'disabled title="既有議程以代碼記錄路徑，建立後不可修改"'}
                 placeholder="例：PM" oninput="window.__pwPathField('code',this.value)">
        </label>
        <label class="grow">英文名稱 English
          <input type="text" value="${esc(p.en)}" oninput="window.__pwPathField('en',this.value)">
        </label>
        <label class="grow">中文名稱
          <input type="text" value="${esc(p.zh)}" oninput="window.__pwPathField('zh',this.value)">
        </label>
      </div>
      <div class="pw-editor-actions">
        <label class="pw-check"><input type="checkbox" ${p.legacy ? 'checked' : ''} onchange="window.__pwPathField('legacy',this.checked)"> 已停用（Legacy）</label>
        <button class="pw-icon" title="在清單中上移" ${idx === 0 ? 'disabled' : ''} onclick="window.__pwMovePath(-1)">↑</button>
        <button class="pw-icon" title="在清單中下移" ${idx === draft.paths.length - 1 ? 'disabled' : ''} onclick="window.__pwMovePath(1)">↓</button>
        <button class="btn-danger" onclick="window.__pwDeletePath()">刪除路徑</button>
      </div>
    </div>
    <p class="pw-hint">各級必修專案（含第 1 級、指導計畫、回顧路徑）。選修由「選修清單」共用，本路徑的必修不會重複出現在選修中。${p.legacy
      ? '已停用（Legacy）路徑沒有各級會議角色與教育系列。'
      : '各級還須擔任的會議角色與教育系列簡報，所有現行路徑共用，在「會議角色」與「教育系列」分頁編輯。'}</p>
    <div class="pw-levels">${LEVELS.map((l) => renderList('req', l, p.required[l])).join('')}</div>`;

  return `
    <div class="pw-split">
      <div class="pw-side">
        <ul class="pw-paths">${list}</ul>
        <button class="btn-ghost pw-side-add" onclick="window.__pwAddPath()">＋ 新增路徑</button>
      </div>
      <div class="pw-editor">${editor}</div>
    </div>`;
}

function renderProjectsTab() {
  const q = search.trim().toLowerCase();
  const seriesOptions = (cur) => [`<option value="">Pathways 專案</option>`]
    .concat(SERIES.map((s) => `<option value="${s.code}" ${cur === s.code ? 'selected' : ''}>${esc(s.zh)}</option>`)).join('');
  const rows = draft.projects
    .filter((p) => !q || p.en.toLowerCase().includes(q) || p.zh.toLowerCase().includes(q))
    .filter((p) => kindFilter === 'all' || (kindFilter === 'project' ? !p.series : !!p.series))
    .map((p) => {
      const n = usage(p.k);
      return `<tr>
        <td><select class="pw-series-select" onchange="window.__pwProjectSeries('${p.k}',this.value)">${seriesOptions(p.series)}</select></td>
        <td><input type="text" value="${esc(p.en)}" placeholder="English name" oninput="window.__pwProjectField('${p.k}','en',this.value)"></td>
        <td><input type="text" value="${esc(p.zh)}" placeholder="中文名稱" oninput="window.__pwProjectField('${p.k}','zh',this.value)"></td>
        <td><textarea rows="1" class="pw-dur" placeholder="5'-7'" oninput="window.__pwProjectField('${p.k}','duration',this.value)">${esc(p.duration)}</textarea></td>
        <td><textarea rows="1" class="pw-obj" placeholder="中文（選填）" oninput="window.__pwProjectField('${p.k}','objectives',this.value)">${esc(p.objectives)}</textarea></td>
        <td><textarea rows="1" class="pw-obj" placeholder="English (optional)" oninput="window.__pwProjectField('${p.k}','objectivesEn',this.value)">${esc(p.objectivesEn)}</textarea></td>
        <td class="pw-num">${n ? `${n} 處` : '<span class="pw-muted">未使用</span>'}</td>
        <td class="pw-num"><button class="pw-icon danger" title="刪除專案" onclick="window.__pwDeleteProject('${p.k}')">✕</button></td>
      </tr>`;
    }).join('');
  return `
    <div class="pw-toolbar">
      <input type="text" class="pw-search" placeholder="搜尋專案（中英文皆可）…" value="${esc(search)}" oninput="window.__pwSearch(this.value)">
      <select class="pw-filter" onchange="window.__pwKindFilter(this.value)">
        <option value="all" ${kindFilter === 'all' ? 'selected' : ''}>全部</option>
        <option value="project" ${kindFilter === 'project' ? 'selected' : ''}>Pathways 專案</option>
        <option value="education" ${kindFilter === 'education' ? 'selected' : ''}>教育系列簡報</option>
      </select>
      <span class="pw-muted">共 ${draft.projects.length} 個專案與簡報</span>
      <div class="toolbar-spacer"></div>
      <button class="btn-ghost" onclick="window.__pwAddProject()">＋ 新增專案</button>
    </div>
    <p class="pw-hint">議程以<strong>英文名稱</strong>記錄專案，並依議程語言顯示中文或英文。修改既有專案的名稱後儲存，已存的議程會一併改成新名稱。</p>
    <p class="pw-hint"><strong>建議時長</strong>：議程選了這個專案、而演講時長還是空白或預設的 5'-7' 時自動帶入，不會蓋掉手動改過的時長。專案有好幾段或好幾種選項時可以分行列點，這時不自動帶入，只在議程的時長欄下方提示。<strong>演講目標</strong>：所有分會共用，Word 範本的演講迴圈用 {{演講目標}} 印出；國語演講印中文、英語演講印英文，其中一種沒填就用另一種。</p>
    <p class="pw-hint"><strong>類別</strong>：教育系列簡報（成功分會、更佳講者、卓越領導系列）跟專案一樣可在議程選用，但只能排進「教育系列」分頁的清單；一般 Pathways 專案則只能排進必修與選修。</p>
    <table class="pw-table">
      <thead><tr><th>類別</th><th>英文名稱 English</th><th>中文名稱</th><th>建議時長</th><th>演講目標（中文）</th><th>Objectives (English)</th><th class="pw-num">使用於</th><th></th></tr></thead>
      <tbody>${rows || '<tr><td colspan="8" class="pw-empty">沒有符合的專案</td></tr>'}</tbody>
    </table>`;
}

function renderEducationTab() {
  const note = { 3: '須完成 1 場成功分會系列', 4: '須完成成功分會系列、更佳講者系列各 1 場',
                 5: '須完成成功分會系列、卓越領導系列各 1 場' };
  return `
    <p class="pw-hint">2025 年 10 月起，現行路徑（非 Legacy）第 3～5 級須完成教育系列簡報（每場 10～15 分鐘）。這裡列出各級可選的簡報，所有現行路徑共用；議程的專案選單會依等級列出。簡報本身在「專案」分頁新增或改名，類別選成對應的系列。</p>
    <div class="pw-levels">${LEVELS.map((l) => renderList('edu', l, draft.education[l], note[l] || '目前第 1、2 級沒有教育系列要求')).join('')}</div>`;
}

function renderRolesTab() {
  const level = (l) => {
    const rows = draft.roles[l].map((r, i, list) => `
      <li class="pw-role">
        <label class="pw-role-times">次數
          <input type="number" min="1" max="9" value="${esc(r.times)}" oninput="window.__pwRoleField(${l},'${r.k}','times',this.value)">
        </label>
        <input type="text" class="grow" value="${esc(r.en)}" placeholder="English，多個選項以 / 分隔" oninput="window.__pwRoleField(${l},'${r.k}','en',this.value)">
        <input type="text" class="grow" value="${esc(r.zh)}" placeholder="中文，順序同英文" oninput="window.__pwRoleField(${l},'${r.k}','zh',this.value)">
        <span class="pw-item-actions">
          <button class="pw-icon" title="上移" ${i === 0 ? 'disabled' : ''} onclick="window.__pwMoveRole(${l},${i},-1)">↑</button>
          <button class="pw-icon" title="下移" ${i === list.length - 1 ? 'disabled' : ''} onclick="window.__pwMoveRole(${l},${i},1)">↓</button>
          <button class="pw-icon danger" title="移除" onclick="window.__pwRemoveRole(${l},${i})">✕</button>
        </span>
      </li>`).join('');
    return `
      <div class="pw-level pw-level-wide">
        <div class="pw-level-head">第 ${l} 級 Level ${l}</div>
        ${rows ? `<ol class="pw-list">${rows}</ol>` : '<div class="pw-empty">（沒有會議角色要求）</div>'}
        <button class="btn-ghost pw-role-add" onclick="window.__pwAddRole(${l})">＋ 新增角色要求</button>
      </div>`;
  };
  return `
    <p class="pw-hint">2025 年 10 月起，現行路徑（非 Legacy）每一級開頭都有須擔任的會議角色，必須在<strong>進行該級期間</strong>擔任才算，之前當過的不能補算。每一列是一項要求：擔任「次數」次，角色任選其一（以 / 分隔，中文順序要和英文一致）。第 1 級須先擔任即席演講者才能講 Ice Breaker；Evaluation and Feedback 專案內含一次個別講評員。</p>
    <div class="pw-levels pw-levels-wide">${LEVELS.map(level).join('')}</div>`;
}

function renderElectivesTab() {
  return `
    <p class="pw-hint">選修清單由所有路徑共用。某專案若是該路徑的必修，就不會出現在該路徑的選修選單中。</p>
    <div class="pw-levels">${LEVELS.map((l) => renderList('elec', l, draft.electives[l], l < 3 ? '目前 Pathways 第 1、2 級沒有選修' : '')).join('')}</div>`;
}

// ---------------------------------------------------------------- edits
function listFor(scope, level) {
  if (scope === 'req') return currentPath().required[level];
  return scope === 'edu' ? draft.education[level] : draft.electives[level];
}

// Typing must not re-render (that would drop focus): apply the edit, patch
// whatever small label mirrors it, and refresh only the save state.
function focusKeep(fn) {
  fn();
  changed();
}

const handlers = {
  setTab(t) { tab = t; render(); },
  select(i) { selected = draft.paths[i]; render(); },
  render() { render(); },
  move(scope, level, i, d) {
    const list = listFor(scope, level);
    [list[i], list[i + d]] = [list[i + d], list[i]];
    render();
  },
  remove(scope, level, i) { listFor(scope, level).splice(i, 1); render(); },
  add(scope, level, k) { if (k) { listFor(scope, level).push(k); render(); } },
  pathField(field, value) {
    const p = currentPath();
    if (field === 'code') {
      p.code = value.trim().toUpperCase();
      return focusKeep(() => {
        const label = document.querySelector('.pw-path.active .pw-path-code');
        if (label) label.textContent = p.code || '新';
      });
    }
    p[field] = value;
    if (field === 'legacy') return render();
    focusKeep(() => {
      const label = document.querySelector('.pw-path.active .pw-path-name');
      if (label) label.textContent = p.zh || p.en || '（未命名）';
    });
  },
  movePath(d) {
    const i = draft.paths.indexOf(currentPath());
    [draft.paths[i], draft.paths[i + d]] = [draft.paths[i + d], draft.paths[i]];
    render();
  },
  addPath() {
    const path = { code: '', en: '', zh: '', legacy: false, isNew: true,
                   required: Object.fromEntries(LEVELS.map((l) => [l, []])) };
    // Pre-fill Level 1 from an existing current path — it's the same on every path.
    const model = draft.paths.find((p) => !p.legacy);
    if (model) path.required[1] = [...model.required[1]];
    draft.paths.push(path);
    selected = path;
    render();
    document.querySelector('.pw-fields input')?.focus();
  },
  deletePath() {
    const p = currentPath();
    if (!confirm(`確定刪除路徑「${p.code} ${p.zh || p.en}」？\n既有議程上已選的代碼會保留，改以「其他／自訂」文字顯示。`)) return;
    draft.paths.splice(draft.paths.indexOf(p), 1);
    selected = draft.paths[0] || null;
    render();
  },
  projectField(k, field, value) { focusKeep(() => { project(k)[field] = value; }); },
  projectSeries(k, value) {
    const p = project(k);
    p.series = value;
    // A project changing kind leaves the lists it no longer belongs in.
    if (value) {
      draft.paths.forEach((x) => LEVELS.forEach((l) => { x.required[l] = x.required[l].filter((y) => y !== k); }));
      LEVELS.forEach((l) => { draft.electives[l] = draft.electives[l].filter((y) => y !== k); });
      if (!p.duration.trim()) p.duration = "10'-15'";
    } else {
      LEVELS.forEach((l) => { draft.education[l] = draft.education[l].filter((y) => y !== k); });
    }
    render();
  },
  kindFilter(v) { kindFilter = v; render(); },
  roleField(level, k, field, value) {
    focusKeep(() => { draft.roles[level].find((r) => r.k === k)[field] = value; });
  },
  addRole(level) {
    draft.roles[level].push({ k: `r${nextKey++}`, times: 1, en: '', zh: '' });
    render();
    const inputs = document.querySelectorAll(`.pw-levels-wide .pw-level:nth-child(${level}) .pw-role input[type=text]`);
    inputs[inputs.length - 2]?.focus();
  },
  moveRole(level, i, d) {
    const list = draft.roles[level];
    [list[i], list[i + d]] = [list[i + d], list[i]];
    render();
  },
  removeRole(level, i) { draft.roles[level].splice(i, 1); render(); },
  addProject() {
    const k = `p${nextKey++}`;
    draft.projects.unshift({ k, id: null, en: '', zh: '', duration: '', objectives: '', objectivesEn: '',
                             series: kindFilter === 'education' ? 'SCS' : '' });
    search = '';
    render();
    document.querySelector('.pw-table tbody input')?.focus();
  },
  deleteProject(k) {
    const n = usage(k);
    const name = projectText(k) || '這個專案';
    if (!confirm(n ? `「${name}」目前用在 ${n} 個清單中，刪除後會一併移除。確定？` : `確定刪除「${name}」？`)) return;
    draft.projects = draft.projects.filter((p) => p.k !== k);
    draft.paths.forEach((p) => LEVELS.forEach((l) => { p.required[l] = p.required[l].filter((x) => x !== k); }));
    LEVELS.forEach((l) => { draft.electives[l] = draft.electives[l].filter((x) => x !== k); });
    LEVELS.forEach((l) => { draft.education[l] = draft.education[l].filter((x) => x !== k); });
    render();
  },
  search(v) {
    search = v;
    const pos = document.activeElement?.selectionStart;
    render();
    const el = document.querySelector('.pw-search');
    el?.focus();
    el?.setSelectionRange(pos, pos);
  },
};

// ---------------------------------------------------------------- save
function validate(payload) {
  const seen = new Set();
  for (const p of payload.projects) {
    if (!p.en) return '有專案的英文名稱是空白的';
    if (seen.has(p.en.toLowerCase())) return `專案名稱重複：${p.en}`;
    seen.add(p.en.toLowerCase());
  }
  const codes = new Set();
  for (const p of payload.paths) {
    if (!p.code) return `新路徑「${p.zh || p.en || '未命名'}」還沒填代碼`;
    if (!/^[A-Z]{2,4}$/.test(p.code)) return `路徑代碼「${p.code}」須為 2～4 個英文字母`;
    if (codes.has(p.code)) return `路徑代碼重複：${p.code}`;
    codes.add(p.code);
    if (!p.en) return `${p.code} 的英文名稱不可空白`;
  }
  for (const l of LEVELS) {
    for (const r of draft.roles[l]) {
      const { error } = roleOptions(r);
      if (error) return `會議角色第 ${l} 級：${error}`;
      const t = Number(r.times);
      if (!Number.isInteger(t) || t < 1 || t > 9) return `會議角色第 ${l} 級：次數須為 1～9`;
    }
  }
  return '';
}

async function save() {
  if (!isDirty()) return;
  const payload = toPayload();
  const problem = validate(payload);
  if (problem) { toast(problem, true); return; }
  setSaveDisabled?.(true);
  setSaveLabel?.('儲存中…');
  try {
    const res = await apiJson('/pathways', { method: 'PUT', body: payload });
    setPathwayCatalog(res);
    resetDraft();
    render();
    toast(res.renamedAgendas
      ? `已儲存，並更新了 ${res.renamedAgendas} 份議程中改名的專案`
      : '已儲存 Pathways 目錄');
  } catch (e) {
    toast(e.message || '儲存失敗', true);
    changed();
  } finally {
    setSaveLabel?.('儲存變更');
  }
}

function discard() {
  if (!isDirty() || !confirm('確定要捨棄所有未儲存的變更嗎？')) return;
  resetDraft();
  render();
}

// ---------------------------------------------------------------- init
async function checkPathwaysAuth() {
  try {
    const data = await apiJson('/auth/verify');
    setAuth(data.username, data.role, data.club_id, data.must_change_pw, data.memberships);
    if (data.must_change_pw) { location.href = withBase('/change-password'); return false; }
    document.getElementById('navUser').textContent = data.username;
    document.getElementById('userAvatar').textContent = data.username.slice(0, 1).toUpperCase();
    applyRoleUI();
    return true;
  } catch {
    clearAuth();
    location.href = withBase('/login');
    return false;
  }
}

export default function PathwaysPage() {
  const [saveDisabled, setSaveDisabledState] = useState(true);
  const [saveLabel, setSaveLabelState] = useState('儲存變更');

  useEffect(() => {
    // Bridge for onclick="..." strings inside the innerHTML renders.
    window.__pwSelect        = handlers.select;
    window.__pwRender        = handlers.render;
    window.__pwMove          = handlers.move;
    window.__pwRemove        = handlers.remove;
    window.__pwAdd           = handlers.add;
    window.__pwPathField     = handlers.pathField;
    window.__pwMovePath      = handlers.movePath;
    window.__pwAddPath       = handlers.addPath;
    window.__pwDeletePath    = handlers.deletePath;
    window.__pwProjectField  = handlers.projectField;
    window.__pwAddProject    = handlers.addProject;
    window.__pwDeleteProject = handlers.deleteProject;
    window.__pwSearch        = handlers.search;
    window.__pwProjectSeries = handlers.projectSeries;
    window.__pwKindFilter    = handlers.kindFilter;
    window.__pwRoleField     = handlers.roleField;
    window.__pwAddRole       = handlers.addRole;
    window.__pwMoveRole      = handlers.moveRole;
    window.__pwRemoveRole    = handlers.removeRole;
    setSaveDisabled = setSaveDisabledState;
    setSaveLabel = setSaveLabelState;

    const onKeydown = (e) => {          // Ctrl/Cmd+S saves
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); save(); }
    };
    const onBeforeUnload = (e) => { if (isDirty()) { e.preventDefault(); e.returnValue = ''; } };
    document.addEventListener('keydown', onKeydown);
    window.addEventListener('beforeunload', onBeforeUnload);

    (async function init() {
      applyRoleUI();
      if (!(await checkPathwaysAuth())) return;
      const body = document.getElementById('pwBody');
      if (!isSystemAdmin()) {
        body.innerHTML = '<div class="pw-empty-big">Pathways 目錄為全站共用，只有系統管理員可以編輯。</div>';
        return;
      }
      if (!(await loadPathways({ force: true }))) {
        body.innerHTML = '<div class="pw-empty-big">載入 Pathways 目錄失敗，請重新整理再試。</div>';
        return;
      }
      resetDraft();
      render();
    })();

    return () => {
      ['Select', 'Render', 'Move', 'Remove', 'Add', 'PathField', 'MovePath', 'AddPath', 'DeletePath',
       'ProjectField', 'AddProject', 'DeleteProject', 'Search', 'ProjectSeries', 'KindFilter',
       'RoleField', 'AddRole', 'MoveRole', 'RemoveRole'].forEach((n) => { delete window[`__pw${n}`]; });
      setSaveDisabled = null;
      setSaveLabel = null;
      document.removeEventListener('keydown', onKeydown);
      window.removeEventListener('beforeunload', onBeforeUnload);
    };
  }, []);

  return (
    <>
      <Sidebar active="pathways" />

      <div className="main-area">
        <header className="topbar">
          <div className="topbar-title">Pathways 路徑管理</div>
          <div className="topbar-actions system-admin-only" style={{ display: 'none' }}>
            <span className="save-state" id="saveState">已同步</span>
            <button className="btn-ghost" onClick={discard}>捨棄變更</button>
            <button className="btn-add" onClick={save} disabled={saveDisabled}>{saveLabel}</button>
          </div>
        </header>

        <div className="content">
          <div className="pw-tabs system-admin-only" style={{ display: 'none' }}>
            <button className="pw-tab active" data-tab="paths" onClick={() => handlers.setTab('paths')}>路徑與必修</button>
            <button className="pw-tab" data-tab="projects" onClick={() => handlers.setTab('projects')}>專案</button>
            <button className="pw-tab" data-tab="electives" onClick={() => handlers.setTab('electives')}>選修清單</button>
            <button className="pw-tab" data-tab="education" onClick={() => handlers.setTab('education')}>教育系列</button>
            <button className="pw-tab" data-tab="roles" onClick={() => handlers.setTab('roles')}>會議角色</button>
          </div>
          <div className="pw-card" id="pwBody">
            <div className="loading-spinner"><div className="spinner"></div></div>
          </div>
        </div>
      </div>

      <div id="toast" className="toast"></div>
    </>
  );
}
