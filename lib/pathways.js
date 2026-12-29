'use client';

// Toastmasters Pathways catalog — paths, levels and projects, bilingual.
//
// The data lives in the database (migration 0013) and is edited on the
// 「Pathways 路徑管理」page (/pathways); nothing here is hard-coded. Pages that
// use it call `loadPathways()` once during init, then everything below reads
// the loaded copy synchronously — the agenda editor and the role matrix build
// their forms as HTML strings and can't await mid-render.
//
// A speech stores the project's English name in `pathwayProject`;
// `projectName()` localizes it at render time. Anything that isn't a known
// project (free-text notes, values imported from the roles sheet) is kept and
// printed verbatim.

import { apiJson } from './api';

export const LEVELS = [1, 2, 3, 4, 5];

/**
 * The Education Series (Pathways enhancements, October 2025). A presentation
 * from one is stored as a project whose `series` is the code; ordinary
 * Pathways projects have series ''. Which presentations count at which level
 * (`catalog.education`) and the meeting roles each level requires
 * (`catalog.roles`) apply to every path that isn't legacy.
 */
export const SERIES = [
  { code: 'SCS', en: 'The Successful Club Series', zh: '成功分會系列' },
  { code: 'BSS', en: 'The Better Speaker Series', zh: '更佳講者系列' },
  { code: 'LES', en: 'The Leadership Excellence Series', zh: '卓越領導系列' },
];
const seriesByCode = new Map(SERIES.map((s) => [s.code, s]));

/** `成功分會系列 The Successful Club Series` — '' for an ordinary project. */
export function seriesLabel(code) {
  const s = seriesByCode.get(code);
  return s ? `${s.zh} ${s.en}` : '';
}

let catalog = { projects: [], paths: [], electives: {}, education: {}, roles: {} };
let zhByEn = new Map();      // English → 中文
let infoByEn = new Map();    // English → { duration, objectives, objectivesEn, series }
let byKey = new Map();       // lower-cased en or zh → English
let pathByCode = new Map();  // code → path

/** Swap in a catalog as returned by GET /api/pathways. */
export function setPathwayCatalog(data) {
  catalog = {
    projects: data?.projects || [],
    paths: data?.paths || [],
    electives: data?.electives || {},
    education: data?.education || {},
    roles: data?.roles || {},
  };
  zhByEn = new Map(catalog.projects.map((p) => [p.en, p.zh]));
  infoByEn = new Map(catalog.projects.map((p) => [p.en, {
    duration: p.duration || '', objectives: p.objectives || '', objectivesEn: p.objectivesEn || '',
    series: p.series || '' }]));
  byKey = new Map();
  catalog.projects.forEach((p) => {
    byKey.set(p.en.toLowerCase(), p.en);
    if (p.zh) byKey.set(p.zh.toLowerCase(), p.en);
  });
  pathByCode = new Map(catalog.paths.map((p) => [p.code, p]));
}

let loading = null;

/**
 * Fetch the catalog once per page load (repeat calls share the request).
 * Resolves to false on failure — the dropdowns then only offer "不指定" and
 * keep whatever the agenda already stores.
 */
export function loadPathways({ force = false } = {}) {
  if (!loading || force) {
    loading = apiJson('/pathways')
      .then((data) => { setPathwayCatalog(data); return true; })
      .catch(() => { loading = null; return false; });
  }
  return loading;
}

/** A deep copy of the loaded catalog, for the admin page to edit as a draft. */
export function getPathwayCatalog() {
  return JSON.parse(JSON.stringify(catalog));
}

/** `[[code, name], …]` in display order — the agenda templates' right panel. */
export function pathwayPairs(lang) {
  return catalog.paths.map((p) => [p.code, lang === 'zh' ? (p.zh || p.en) : p.en]);
}

/** `[{ code, en, zh, legacy }, …]` in display order. */
export function pathwayList() {
  return catalog.paths.map(({ code, en, zh, legacy }) => ({ code, en, zh, legacy }));
}

export function pathwayCodes() {
  return catalog.paths.map((p) => p.code);
}

/** Stored `pathwayLevel` — `L3`, or `L3P2` with a project number. */
export const levelValue = (n, project = 0) => (project ? `L${n}P${project}` : `L${n}`);

/**
 * Level number from any stored level string: `L3` → 3, `L1P3` → 1, `4-1` → 4
 * (the roles-sheet `PM 4-1` form). 0 when there is none.
 */
export function levelNumber(raw) {
  const m = String(raw || '').match(/[1-5]/);
  return m ? Number(m[0]) : 0;
}

const requiredFor = (path, level) => path.required?.[String(level)] || [];
const educationFor = (level) => catalog.education[String(level)] || [];

/** The Education Series code of a project ('' for an ordinary project). */
export function projectSeries(raw) {
  return infoByEn.get(canonicalProject(raw))?.series || '';
}

/**
 * A level's Education Series presentations as `{ level, kind: 'education',
 * series, items }` groups, one per series. Legacy paths have none.
 */
function educationGroups(path, level) {
  if (path?.legacy) return [];
  const items = educationFor(level);
  return SERIES
    .map((s) => ({ level, kind: 'education', series: s.code,
                   items: items.filter((p) => infoByEn.get(p)?.series === s.code) }))
    .filter((g) => g.items.length);
}

/**
 * Projects to offer for a path + level, as `[{ level, kind, items }]` groups
 * (`kind` is 'required' | 'elective' | 'any' | 'education'). A path never
 * offers its own required projects as electives. Missing path → every current
 * path's projects for that level merged; missing level → every level.
 * Education Series presentations follow each level's projects, by series.
 */
export function projectGroups(code, level) {
  const levels = level ? [level] : LEVELS;
  const path = pathByCode.get(code);
  return levels.flatMap((l) => {
    const pool = catalog.electives[String(l)] || [];
    if (path) {
      const own = new Set(LEVELS.flatMap((x) => requiredFor(path, x)));
      const electives = pool.filter((p) => !own.has(p));
      return [
        { level: l, kind: 'required', items: requiredFor(path, l) },
        ...(electives.length ? [{ level: l, kind: 'elective', items: electives }] : []),
        ...educationGroups(path, l),
      ];
    }
    const merged = new Set(pool);
    catalog.paths.filter((p) => !p.legacy).forEach((p) => requiredFor(p, l).forEach((x) => merged.add(x)));
    return [
      ...(merged.size ? [{ level: l, kind: 'any', items: [...merged].sort() }] : []),
      ...educationGroups(null, l),
    ];
  });
}

/**
 * The level a project belongs to on `code`'s path, else 0: the level it is
 * required at, or — for an Education Series presentation on a path that isn't
 * legacy (or no path yet) — the one level it counts at.
 */
export function requiredLevelOf(code, project) {
  const path = pathByCode.get(code);
  const req = path ? LEVELS.find((l) => requiredFor(path, l).includes(project)) : 0;
  if (req || path?.legacy) return req || 0;
  const edu = LEVELS.filter((l) => educationFor(l).includes(project));
  return edu.length === 1 ? edu[0] : 0;
}

// ---- project numbers (the P2 in L3P2)
// Toastmasters publishes no such numbers; this is the clubs' convention: a
// level's required projects in catalog order, then its electives, and Reflect
// on Your Path always last (required L5P1, elective L5P2, Reflect L5P3).
const ELECTIVE_COUNT = { 3: 2, 4: 1, 5: 1 }; // electives a member completes at each level
const LAST_PROJECT = 'Reflect on Your Path';

function requiredNumber(path, level, project) {
  const req = requiredFor(path, level);
  if (!req.includes(project)) return 0;
  const others = req.filter((p) => p !== LAST_PROJECT);
  return project === LAST_PROJECT
    ? others.length + (ELECTIVE_COUNT[level] || 0) + 1
    : others.indexOf(project) + 1;
}

/** The numbers an elective can have at `level` on `path`: two at level 3, else one. */
function electiveNumbers(path, level, project) {
  if (LEVELS.some((l) => requiredFor(path, l).includes(project)) || !(catalog.electives[String(level)] || []).includes(project)) return [];
  const first = requiredFor(path, level).filter((p) => p !== LAST_PROJECT).length + 1;
  return Array.from({ length: ELECTIVE_COUNT[level] || 0 }, (_, i) => first + i);
}

/**
 * The project numbers `project` can have at `level`: one when it is settled,
 * two for a level 3 elective (depends on the order the member did them in),
 * none for Education Series presentations, custom text, or — with no path
 * chosen — a project the current paths number differently.
 */
export function projectNumbers(code, level, project) {
  const en = canonicalProject(project);
  if (!en || !level) return [];
  const on = (path) => {
    const n = requiredNumber(path, level, en);
    return n ? [n] : electiveNumbers(path, level, en);
  };
  const path = pathByCode.get(code);
  if (path) return on(path);
  if (code) return [];
  const all = catalog.paths.filter((p) => !p.legacy).map(on);
  return all.length && all.every((x) => x.join() === all[0].join()) ? all[0] : [];
}

/** The one level `project` can be done at on `code`'s path (or on every current path), else 0. */
function onlyLevelOf(code, project) {
  const own = requiredLevelOf(code, project);
  if (own) return own;
  const levels = LEVELS.filter((l) => projectNumbers(code, l, project).length);
  return levels.length === 1 ? levels[0] : 0;
}

/**
 * The `pathwayLevel` to store after a speech's path or project changed, with
 * the project number filled in — or null to leave `current` alone. A level
 * typed as free text, and any speech without a catalog project, is never
 * touched. A level 3 elective keeps a P2/P3 already chosen, else gets just
 * `L3` for the user to number.
 */
export function suggestedLevel(code, current, project) {
  const cur = String(current || '').trim();
  const en = canonicalProject(project);
  if (!en || (cur && !/^L[1-5](P\d+)?$/.test(cur))) return null;
  const level = levelNumber(cur) || onlyLevelOf(code, en);
  if (!level) return null;
  const numbers = projectNumbers(code, level, en);
  const chosen = Number((cur.match(/P(\d+)$/) || [])[1] || 0);
  const next = numbers.length === 1 ? levelValue(level, numbers[0])
    : levelValue(level, numbers.includes(chosen) ? chosen : 0);
  return next === cur ? null : next;
}

/** What to tell the user when the number is theirs to pick, '' when it isn't. */
export function levelHint(code, current, project) {
  const m = String(current || '').trim().match(/^L([1-5])$/);
  const numbers = m ? projectNumbers(code, Number(m[1]), project) : [];
  return numbers.length > 1
    ? `第 ${m[1]} 級選修請依完成順序選 ${numbers.map((n) => levelValue(m[1], n)).join(' 或 ')}`
    : '';
}

/** How many numbered projects a level has, for the level dropdown. */
function numberedProjects(level) {
  return Math.max(0, ...catalog.paths.map((p) => requiredFor(p, level).length)) + (ELECTIVE_COUNT[level] || 0);
}

/**
 * The meeting roles a level requires: `[{ times, options: [{ en, zh }] }]`,
 * each met by serving `times` times in any one of `options`. Legacy paths
 * have none.
 */
export function levelRoles(code, level) {
  if (pathByCode.get(code)?.legacy) return [];
  return catalog.roles[String(level)] || [];
}

/**
 * Canonical English name for a stored project value — accepts either
 * language, ignoring case/extra spaces. '' when it isn't a catalog project.
 */
export function canonicalProject(raw) {
  const v = String(raw || '').replace(/\s+/g, ' ').trim();
  if (!v) return '';
  return byKey.get(v.toLowerCase()) || '';
}

/** A project's name in `lang` ('en' | 'zh'); unknown values come back unchanged. */
export function projectName(raw, lang) {
  const en = canonicalProject(raw);
  if (!en) return String(raw || '');
  return lang === 'zh' ? (zhByEn.get(en) || en) : en;
}

/** The speech length a new speech starts with (app/agenda/page.js, app/roles/page.js). */
export const DEFAULT_SPEECH_DURATION = "5'-7'";

/**
 * A project's 建議時長 as entered on 「Pathways 路徑管理」 — one length
 * (5'-7') or, for projects with several parts or options, a bulleted list.
 */
export function projectDurationNote(raw) {
  return infoByEn.get(canonicalProject(raw))?.duration || '';
}

/** A 建議時長 written as a list — several lines, or a line starting with •. */
export function isDurationList(d) {
  const s = String(d || '').trim();
  return s.includes('\n') || s.startsWith('•');
}

/**
 * The length an agenda can take over as-is: the 建議時長 when it is a single
 * length, '' when there is none or it is a list (shown as a hint instead).
 */
export function projectDuration(raw) {
  const d = projectDurationNote(raw).trim();
  return d && !isDurationList(d) ? d : '';
}

/**
 * A project's speech objectives — the Word mark {{演講目標}} — in the speech's
 * language (`speechLang` 'zh' → 中文, otherwise English), falling back to the
 * other language when that one is blank.
 */
export function projectObjectives(raw, speechLang = 'zh') {
  const info = infoByEn.get(canonicalProject(raw));
  if (!info) return '';
  return speechLang === 'zh' ? (info.objectives || info.objectivesEn) : (info.objectivesEn || info.objectives);
}

/**
 * The speech length to switch to when a speech's project changes from
 * `prevProject` to `project`, or null to leave `current` alone. Only a length
 * nobody chose is replaced: blank, the 5'-7' default, or the previous
 * project's suggestion (filled in by this same rule). A project without a
 * suggestion puts an auto-filled length back to the default.
 */
export function suggestedDuration(current, prevProject, project) {
  const cur = String(current || '').trim();
  const prev = projectDuration(prevProject);
  const auto = !cur || cur === DEFAULT_SPEECH_DURATION || (prev && cur === prev);
  if (!auto) return null;
  const next = projectDuration(project) || DEFAULT_SPEECH_DURATION;
  return next === cur ? null : next;
}

/** Bilingual label for editor dropdowns: `Ice Breaker｜初試啼聲`. */
export function projectLabel(en) {
  const zh = zhByEn.get(en);
  return zh ? `${en}｜${zh}` : en;
}

// ---------------------------------------------------------------- <select> HTML
// Shared by the agenda editor and the /roles matrix, both of which build their
// forms as HTML strings. Each field pairs its <select> with a text box for
// values outside the catalog.

/** Option value that stands for "type your own" — the caller shows a text box. */
export const CUSTOM_VALUE = '__custom__';

const escHtml = (s) => String(s ?? '')
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const NONE = '<option value="">— 不指定 —</option>';
const CUSTOM_OPTION = `<option value="${CUSTOM_VALUE}">其他／自訂 Other…</option>`;

/**
 * Every select builder returns `{ html, value, custom }`: the options, the
 * value to put on the <select>, and whether the stored value is one the
 * catalog doesn't know — typed by hand, imported from the roles sheet, or
 * removed from the catalog since. Such a value selects the CUSTOM_VALUE
 * option and the caller shows it in its text box, so it stays editable and is
 * never rewritten by just opening the form.
 */
function withCustom(body, raw, known, value) {
  const custom = !!raw && !known;
  return { html: NONE + body + CUSTOM_OPTION, value: custom ? CUSTOM_VALUE : value, custom };
}

export function pathwaySelect(raw = '') {
  const opt = (p) => `<option value="${escHtml(p.code)}">${escHtml(`${p.code} — ${p.en}${p.zh ? `｜${p.zh}` : ''}`)}</option>`;
  const group = (label, list) => (list.length ? `<optgroup label="${label}">${list.map(opt).join('')}</optgroup>` : '');
  const body = group('現行路徑 Current', catalog.paths.filter((p) => !p.legacy))
    + group('已停用 Legacy', catalog.paths.filter((p) => p.legacy));
  return withCustom(body, raw, pathByCode.has(raw), raw);
}

export function levelSelect(raw = '') {
  const values = [];
  const body = LEVELS.map((n) => {
    const numbered = Array.from({ length: numberedProjects(n) }, (_, i) => levelValue(n, i + 1));
    values.push(levelValue(n), ...numbered);
    return `<optgroup label="第 ${n} 級 Level ${n}"><option value="${levelValue(n)}">${levelValue(n)}（不標專案編號）</option>`
      + numbered.map((v) => `<option value="${v}">${v}</option>`).join('') + '</optgroup>';
  }).join('');
  return withCustom(body, raw, values.includes(raw), raw);
}

/** Project options, filtered by the speech's path + level. */
export function projectSelect(code, level, raw = '') {
  const current = canonicalProject(raw);
  const groups = projectGroups(code, levelNumber(level));
  const kindLabel = (g) => ({
    required: ' · 必修 Required', elective: ' · 選修 Electives', any: '',
    education: ` · 教育系列 ${seriesLabel(g.series)}`,
  })[g.kind];
  const opt = (p) => `<option value="${escHtml(p)}">${escHtml(projectLabel(p))}</option>`;
  const listed = groups.some((g) => g.items.includes(current));
  const body = (current && !listed ? `<optgroup label="目前的專案 Current">${opt(current)}</optgroup>` : '')
    + groups.map((g) => `<optgroup label="${escHtml(`第 ${g.level} 級 Level ${g.level}${kindLabel(g)}`)}">`
      + g.items.map(opt).join('') + '</optgroup>').join('');
  return withCustom(body, raw, !!current, current);
}
