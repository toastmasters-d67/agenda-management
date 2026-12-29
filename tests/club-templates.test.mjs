import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { test } from 'node:test';
const source = await readFile(new URL('../lib/clubTemplates.js', import.meta.url), 'utf8');
const { clubTemplates, findClubTemplate, clubForTemplate, pickWordUrl } = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);

const club = {
  id: 4, name: 'P', template_key: 'chillhihigh',
  settings: {
    venue: 'V', word_template_url: 'zh.docx', word_template_url_en: 'en.docx',
    agenda_templates: [
      { id: 'tcontest', name: '演講比賽', template_key: 'standard', word_template_url: 'contest.docx' },
      { id: 'tevent', name: '特別活動', template_key: 'china', word_template_url: null },
    ],
  },
};

test('the default comes first; a club without extras has just that one', () => {
  assert.deepEqual(clubTemplates(club).map((t) => t.id), ['', 'tcontest', 'tevent']);
  assert.equal(clubTemplates({ template_key: 'china' })[0].template_key, 'china');
  assert.deepEqual(clubTemplates(null).map((t) => t.template_key), ['standard']);
});
test('older agendas and ones whose template was deleted use the default', () => {
  assert.equal(findClubTemplate(club, undefined).id, '');
  assert.equal(findClubTemplate(club, 'tgone').id, '');
  assert.equal(clubForTemplate(club, 'tgone'), club);
  assert.equal(clubForTemplate(null, 'tcontest'), null);
});
test('an extra template swaps layout and Word file only, for both languages', () => {
  const c = clubForTemplate(club, 'tcontest');
  assert.equal(c.template_key, 'standard');
  assert.equal(c.settings.word_template_url, 'contest.docx');
  assert.equal(c.settings.word_template_url_en, 'contest.docx');
  assert.equal(c.settings.venue, 'V');
  assert.equal(club.template_key, 'chillhihigh');                    // the record is untouched
  // Without a Word file it is the web layout — not the default's Word file.
  assert.equal(clubForTemplate(club, 'tevent').settings.word_template_url, null);
});
test('a layout without a language switch uses whichever Word file there is', () => {
  const en = { word_template_url_en: 'en.docx' };
  assert.equal(pickWordUrl(en, 'zh', true), 'en.docx');              // the reported bug
  assert.equal(pickWordUrl(en, 'zh', false), null);                  // switchable: strict per language
  assert.equal(pickWordUrl(en, 'en', false), 'en.docx');
  assert.equal(pickWordUrl({ word_template_url: 'zh.docx', ...en }, 'zh', true), 'zh.docx');
  assert.equal(pickWordUrl(null, 'zh', true), null);
});
