import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { test } from 'node:test';

const dataUrl = (js) => `data:text/javascript;base64,${Buffer.from(js).toString('base64')}`;
const source = await readFile(new URL('../lib/pathways.js', import.meta.url), 'utf8');
const { setPathwayCatalog, suggestedLevel, levelHint, levelSelect } = await import(
  dataUrl(source.replace("'./api'", `'${dataUrl('export const apiJson = () => {};')}'`)));

const L1 = ['Ice Breaker', 'Writing a Speech with Purpose', 'Vocal Variety', 'Evaluation and Feedback'];
const REFLECT = 'Reflect on Your Path';
const path = (code, l2, l3, l4, l5, legacy = false) => ({ code, en: code, zh: '', legacy,
  required: { 1: L1, 2: [...l2, 'Mentoring'], 3: [l3], 4: [l4], 5: [l5, REFLECT] } });
const paths = [
  path('EH', ['Know Your Sense of Humor', 'Connect with Your Audience'], 'Engage', 'Impromptu', 'Deliver Humor'),
  path('PM', ['Communication Style', 'Body Language'], 'Persuasive Speaking', 'Difficult Audience', 'Professional'),
  path('IP', ['Connect with Your Audience', 'Leadership Style'], 'Proposal', 'Projects', 'High Performance', true),
];
const electives = { 3: ['Connect with Your Audience', 'Storytelling'], 4: ['Question-and-Answer Session', 'Difficult Audience'],
  5: ['Ethical Leadership', 'Professional'] };
const education = { 3: ['Moments of Truth'] };
const names = new Set([...paths.flatMap((p) => Object.values(p.required).flat()), ...Object.values(electives).flat()]);
setPathwayCatalog({ paths, electives, education, projects: [
  ...[...names].map((en) => ({ en, zh: en === 'Ice Breaker' ? '初試啼聲' : '' })),
  { en: 'Moments of Truth', zh: '', series: 'SCS' }] });

test('required projects are numbered in catalog order', () => {
  assert.equal(suggestedLevel('EH', '', 'Ice Breaker'), 'L1P1');
  assert.equal(suggestedLevel('EH', 'L1', 'Evaluation and Feedback'), 'L1P4');
  assert.equal(suggestedLevel('EH', 'L1P4', '初試啼聲'), 'L1P1');
  assert.equal(suggestedLevel('EH', '', 'Connect with Your Audience'), 'L2P2');
  assert.equal(suggestedLevel('IP', 'L2P2', 'Connect with Your Audience'), 'L2P1');
  assert.equal(suggestedLevel('PM', '', 'Persuasive Speaking'), 'L3P1');
});

test('level 5 is required, elective, then Reflect on Your Path last', () => {
  assert.equal(suggestedLevel('EH', '', 'Deliver Humor'), 'L5P1');
  assert.equal(suggestedLevel('EH', '', 'Ethical Leadership'), 'L5P2');
  assert.equal(suggestedLevel('EH', '', REFLECT), 'L5P3');
});

test('a level 4 elective is P2; a level 3 elective waits for P2 or P3', () => {
  assert.equal(suggestedLevel('EH', 'L4', 'Question-and-Answer Session'), 'L4P2');
  assert.equal(suggestedLevel('PM', '', 'Difficult Audience'), 'L4P1');
  assert.equal(suggestedLevel('EH', '', 'Storytelling'), 'L3');
  assert.equal(suggestedLevel('EH', 'L3P1', 'Storytelling'), 'L3');
  assert.equal(suggestedLevel('EH', 'L3P3', 'Storytelling'), null);
  assert.match(levelHint('EH', 'L3', 'Storytelling'), /L3P2 或 L3P3/);
  assert.equal(levelHint('EH', 'L3P2', 'Storytelling'), '');
  assert.equal(levelHint('EH', 'L4', 'Question-and-Answer Session'), '');
});

test('without a path only what every current path agrees on is numbered', () => {
  assert.equal(suggestedLevel('', '', 'Writing a Speech with Purpose'), 'L1P2');
  assert.equal(suggestedLevel('', '', 'Mentoring'), 'L2P3');
  assert.equal(suggestedLevel('', '', 'Connect with Your Audience'), null);
});

test('education series get no number; free text is left alone', () => {
  assert.equal(suggestedLevel('EH', '', 'Moments of Truth'), 'L3');
  assert.equal(suggestedLevel('EH', '4-1', 'Ice Breaker'), null);
  assert.equal(suggestedLevel('EH', 'L1P4', '講評與回饋 第二篇'), null);
  assert.equal(suggestedLevel('EH', 'L1P1', ''), null);
});

test('the level dropdown offers numbered levels and keeps unknown text custom', () => {
  assert.equal(levelSelect('L3P3').custom, false);
  assert.equal(levelSelect('L1').custom, false);
  assert.equal(levelSelect('L1P5').custom, true);
  assert.equal(levelSelect('L4P2 Question-and-Answer').custom, true);
});
