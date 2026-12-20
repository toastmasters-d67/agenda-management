// Shared by the HTML agenda and Word export. Workshop minutes belong to the
// existing speech block, so extracting a workshop must not add time twice.
export function speakerSections(bio = '') {
  const lines = String(bio).replace(/\r/g, '').split('\n');
  const sections = { current: [], experience: [], other: [] };
  let key = 'other';
  for (const line of lines) {
    if (line.trim() === '現任') key = 'current';
    else if (line.trim() === '專業經歷') key = 'experience';
    else sections[key].push(line);
  }
  return Object.fromEntries(Object.entries(sections).map(([k, v]) => [k, v.join('\n').trim()]));
}

// The speech slots an agenda prints. Trailing slots nobody filled in (no
// speaker, title or workshop content) are dropped, so a meeting with two
// speakers in three slots prints two, and its speech block's time shrinks to
// match. Only trailing ones: evaluators pair with speeches by position, so a
// blank slot between filled ones stays (printed as TBD). A meeting with no slot
// filled yet keeps them all, as the skeleton to plan with. Web, Word, PDF and
// JPG all go through here so they agree.
const SPEECH_CONTENT = ['speaker', 'title', 'sessionLabel', 'introduction', 'speakerBio', 'pathwayProject'];
export function printedSpeeches(speeches) {
  const list = Array.isArray(speeches) ? speeches : [];
  const filled = (sp) => !!sp && SPEECH_CONTENT.some((k) => String(sp[k] ?? '').trim());
  let end = list.length;
  while (end > 0 && !filled(list[end - 1])) end--;
  return end === 0 ? list : list.slice(0, end);
}

export function workshopLayout(data, times) {
  const speeches = data.speeches || [];
  const workshops = speeches.filter((sp) => sp.sessionType === 'workshop');
  const prepared = speeches.filter((sp) => sp.sessionType !== 'workshop');
  const duration = (sp) => {
    const value = String(sp.duration || '').match(/\d+(?:\.\d+)?/g);
    return value ? Math.max(...value.map(Number)) : 0;
  };
  const workshopMins = workshops.reduce((n, sp) => n + duration(sp), 0);
  if (workshopMins > times.speechMins) throw new Error('工作坊時長不能超過演講整段時長');
  const preparedMins = times.speechMins - workshopMins;
  const add = (time, minutes) => {
    const [h, m] = time.split(':').map(Number);
    const total = h * 60 + m + minutes;
    return `${String(Math.floor(total / 60) % 24).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
  };
  let start = add(times.preparedSpeechStart, preparedMins);
  const blocks = workshops.map((sp) => {
    const mins = duration(sp);
    const block = { ...sp, start, minutes: mins };
    start = add(start, mins);
    return block;
  });
  const requested = data.durationOverrides?.awardsMins;
  const awardsMins = requested !== '' && requested != null
    ? Math.min(times.closingMins, Math.max(0, Number(requested)))
    : Math.floor(times.closingMins / 2);
  const hostMins = times.closingMins - awardsMins;
  return { prepared, preparedMins, workshops: blocks, awardsMins, hostMins,
    awardsStart: add(times.closingStart, hostMins) };
}
