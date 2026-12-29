import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { test } from 'node:test';
const source = await readFile(new URL('../lib/workshop.js', import.meta.url), 'utf8');
const { workshopLayout, printedSpeeches } = await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
const times = { speechMins: 70, preparedSpeechStart: '19:10', closingMins: 4, closingStart: '20:53' };
test('workshop and prepared speech share 70 minutes; closing is 3 + 1', () => {
  const regular = { title: 'Speech', duration: "5'-7'" };
  const workshop = { title: 'Signature', duration: "60'", sessionType: 'workshop', introduction: 'Intro', speakerBio: 'Bio' };
  const out = workshopLayout({ speeches: [regular, workshop], durationOverrides: { awardsMins: 1 } }, times);
  assert.equal(out.preparedMins, 10);
  assert.deepEqual(out.prepared, [regular]);
  assert.equal(out.workshops[0].start, '19:20');
  assert.equal(out.workshops[0].introduction, 'Intro');
  assert.equal(out.workshops[0].speakerBio, 'Bio');
  assert.equal(out.hostMins, 3);
  assert.equal(out.awardsStart, '20:56');
  assert.equal(out.awardsMins, 1);
});
test('ordinary meetings retain their existing speech and closing totals', () => {
  const out = workshopLayout({ speeches: [{ title: 'Normal' }] }, times);
  assert.equal(out.preparedMins, 70);
  assert.equal(out.prepared.length, 1);
  assert.deepEqual(out.workshops, []);
  assert.equal(out.hostMins, 2);
  assert.equal(out.awardsMins, 2);
});
test('multiple workshops start consecutively; excessive time is rejected', () => {
  const data = { speeches: [30, 20].map(n => ({ sessionType: 'workshop', duration: `${n}'` })) };
  assert.deepEqual(workshopLayout(data, times).workshops.map(sp => sp.start), ['19:30', '20:00']);
  assert.throws(() => workshopLayout(data, { ...times, speechMins: 40 }), /工作坊時長/);
});
test('trailing blank speech slots are not printed; inner blanks and an empty skeleton stay', () => {
  const a = { speaker: 'Gloria Chen, DTM', title: 'TBD' };
  const b = { speaker: 'Joseph Teo, MS1' };
  const blank = { title: '', speaker: '', duration: "5'-7'", pathwayCode: '' };
  assert.deepEqual(printedSpeeches([a, b, blank]), [a, b]);
  assert.deepEqual(printedSpeeches([a, blank, b, { speaker: '  ' }]), [a, blank, b]);
  assert.deepEqual(printedSpeeches([blank, blank]), [blank, blank]);
  const workshop = { sessionType: 'workshop', sessionLabel: '調酒工作坊' };
  assert.deepEqual(printedSpeeches([a, workshop]), [a, workshop]);
  assert.deepEqual(printedSpeeches(undefined), []);
});

// The title cell is `white-space: pre-wrap` and vertically centred, so any
// stray <br>, newline or indentation prints as a blank line and pushes the text up.
const dataUrl = (js) => `data:text/javascript;base64,${Buffer.from(js).toString('base64')}`;
const lib = (name) => readFile(new URL(`../lib/${name}.js`, import.meta.url), 'utf8');
const { AGENDA_TEMPLATES } = await import(dataUrl((await lib('agendaTemplates'))
  .replace("'./basePath'", `'${dataUrl(await lib('basePath'))}'`)
  .replace("'./workshop'", `'${dataUrl(source)}'`)));
function renderWorkshop(speech, extra) {
  return AGENDA_TEMPLATES.entrepreneur.render(
    { speeches: [{ sessionType: 'workshop', duration: '15', ...speech }], evaluators: [], evalEvaluators: [], ...extra },
    {},
    {
      t: (k) => k, esc: (v) => String(v ?? ''), calcTimes: () => times, displayMember: (v) => v || '',
      buildSpeechAgendaLine: () => '', formatDate: (v) => v, varietySession: {}, durationLabels: {},
      PATHWAYS: [], PATHWAYS_ZH: [], images: {}, lang: 'zh',
    },
  );
}
const workshopTitleCell = (speech) => renderWorkshop(speech).match(/<td class="agenda-cell workshop-title">([\s\S]*?)<\/td>/)[1];
test('entrepreneur workshop title prints no blank lines for a missing title or introduction', () => {
  assert.equal(workshopTitleCell({ sessionLabel: '新會員入會儀式' }), '<strong>— 新會員入會儀式 —</strong>');
  assert.equal(workshopTitleCell({ sessionLabel: '工作坊', title: '講題' }), '<strong>— 工作坊 —<br>講題</strong>');
  assert.equal(
    workshopTitleCell({ sessionLabel: '調酒工作坊', title: 'A\nB', introduction: 'C\nD' }),
    '<strong>— 調酒工作坊 —<br>A<br>B</strong><p class="workshop-intro">C<br>D</p>',
  );
});
test('entrepreneur workshop host is regular weight unless speakerBold is set', () => {
  const cell = (extra) => renderWorkshop({ sessionLabel: '新會員入會儀式', speaker: 'Host', ...extra }).match(/<td class="taker-cell workshop-bio">([\s\S]*?)<\/td>/)[1];
  assert.equal(cell({}).trim(), 'Host');
  assert.equal(cell({ speakerBold: false }).trim(), 'Host');
  assert.equal(cell({ speakerBold: true }).trim(), '<strong>Host</strong>');
});
test('entrepreneur prints the upcoming meeting dates under the schedule line only when filled', () => {
  const html = renderWorkshop({}, { upcomingDates: ' 1/19 (二)、2/2 (二) ' });
  assert.match(html, /meetingSchedule<\/div>\s*<div class="hmr-text hmr-upcoming"[^>]*>upcomingDates : 1\/19 \(二\)、2\/2 \(二\)<\/div>/);
  for (const upcomingDates of [undefined, '', '  ']) {
    assert.ok(!renderWorkshop({}, { upcomingDates }).includes('hmr-upcoming'));
  }
});
