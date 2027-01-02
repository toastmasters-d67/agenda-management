import test from 'node:test';
import assert from 'node:assert/strict';
import { parseContacts } from '../lib/emailContacts.js';

test('reads people from CSV, Excel and mail-style lines', () => {
  const text = '\ufeff姓名,Email,電話\r\n王小明,Ming@Example.com,0912345678\n"林, 大華"\thua@example.com\n'
    + 'Amy Lin <amy@example.com>\nonly@example.com\n0922000000,tel@example.com\n\nming@example.com';
  assert.deepEqual(parseContacts(text), [
    { email: 'ming@example.com', name: '王小明' },
    { email: 'hua@example.com', name: '林' },
    { email: 'amy@example.com', name: 'Amy Lin' },
    { email: 'only@example.com', name: '' },
    { email: 'tel@example.com', name: '' },
  ]);
});
