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
