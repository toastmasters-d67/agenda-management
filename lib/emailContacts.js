// Reads pasted or CSV text into [{ email, name }]: one person a line, columns
// split by comma, semicolon or tab, in any order. The cell with the address is
// the email, the first other cell with letters in it is the name.
const EMAIL = /[^\s<>"',;，；]+@[^\s<>"',;，；]+\.[^\s<>"',;，；]+/;

export function parseContacts(text) {
  const people = new Map();
  for (const line of String(text || '').replace(/^\ufeff/, '').split(/\r?\n/)) {
    const found = line.match(EMAIL);
    if (!found) continue;                     // a header row, or an empty line
    const email = found[0].toLowerCase();
    const name = line.replace(found[0], '').split(/[,;，；\t<>]/)
      .map((c) => c.replace(/"/g, '').trim()).find((c) => /\p{L}/u.test(c)) || '';
    if (!people.has(email)) people.set(email, { email, name });
  }
  return [...people.values()];
}
