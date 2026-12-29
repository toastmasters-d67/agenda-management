// ----------------------------------------------------------------
// A club's agenda templates (議程版型): the default one — the club's own
// template_key + Word files, what every club had before — and any number of
// named extra ones for other kinds of meetings (特別活動, 演講比賽 …), kept in
// clubs.settings.agenda_templates as
//   [{ id, name, template_key, word_template_url }]
// An agenda names the one it uses in agendas.data.templateId; '' / absent —
// every agenda saved before this existed — or a deleted one is the default.
//
// Written only through PUT /api/clubs/{id}/agenda-templates (議程管理 ›
// 議程版型). Kept free of imports so it runs anywhere (the browser, node tests).
// ----------------------------------------------------------------

export const DEFAULT_TEMPLATE_NAME = '預設版型';

/** Every template of a club, the default (id '') first. */
export function clubTemplates(club) {
  const set = (club && club.settings) || {};
  return [
    {
      id: '',
      name: set.agenda_template_name || DEFAULT_TEMPLATE_NAME,
      template_key: (club && club.template_key) || 'standard',
      word_template_url: set.word_template_url || null,
      word_template_url_en: set.word_template_url_en || null,
    },
    ...(Array.isArray(set.agenda_templates) ? set.agenda_templates : []).filter((t) => t && t.id),
  ];
}

/** The club's template with this id; the default when there is none. */
export function findClubTemplate(club, templateId) {
  const list = clubTemplates(club);
  return list.find((t) => t.id === (templateId || '')) || list[0];
}

/**
 * The club as an agenda using `templateId` sees it: the same record with that
 * template's web layout and Word file in place of the default's, so rendering
 * and export need not know there is more than one. An extra template has one
 * Word file, used whatever the meeting's language: picking the template is
 * already the choice of layout.
 */
export function clubForTemplate(club, templateId) {
  const t = findClubTemplate(club, templateId);
  if (!club || !t.id) return club || null;
  const url = t.word_template_url || null;
  return {
    ...club,
    template_key: t.template_key || 'standard',
    settings: { ...(club.settings || {}), word_template_url: url, word_template_url_en: url },
  };
}

/**
 * The uploaded Word file that sets a meeting's layout, or null. Strict per
 * language — a Chinese file would print Chinese labels on an English meeting —
 * unless the web template has a fixed language (`fixedLang`: no 中/英 switch).
 * There the other slot could never be reached, so either one is used.
 */
export function pickWordUrl(settings, lang, fixedLang) {
  const set = settings || {};
  const [own, other] = lang === 'en'
    ? [set.word_template_url_en, set.word_template_url]
    : [set.word_template_url, set.word_template_url_en];
  return own || (fixedLang ? other : null) || null;
}
