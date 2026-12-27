/** The spending estimate and its Discord messages, on a pretend clock. */
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { beforeEach, test } from "node:test";

import { Hours } from "../src/hours.js";
import { Money, prices } from "../src/money.js";

const LIMITS = { day: 24, month: 700 };
const P = prices({});
const at = (text) => Date.parse(`${text}+05:30`) / 1000; // the users' own time
let hours, money;

beforeEach(() => {
  const db = new DatabaseSync(":memory:");
  const sql = { exec: (q, ...a) => (/^SELECT/.test(q) ? db.prepare(q).all(...a) : (db.prepare(q).run(...a), [])) };
  hours = new Hours(sql);
  money = new Money(sql);
});

/** Look every five minutes for `h` hours, as the Worker does. */
function run(from, h, { on = true, rooms = 0 } = {}) {
  let now = from;
  money.rooms(from, 0); // the looks before this found none
  for (; now <= from + h * 3600; now += 300) {
    if (on) hours.pulse(now, { busy: false, well: true }, LIMITS);
    hours.look(now, on, LIMITS);
    money.rooms(now, rooms);
  }
  hours.look(now, false, LIMITS);
  return now;
}
const near = (a, b, by = 0.02) => assert.ok(Math.abs(a - b) <= by, `${a} is not about ${b}`);
const sent = (now, p = P) => money.report(now, p).map((m) => (money.told(m.what, m.value), m.text));

test("office hours, container hours and what is always paid add up", () => {
  const now = run(at("2027-01-10T10:00"), 5, { rooms: 2 }); // 5 h on, 10 container hours, all free
  near(money.figures(now, P).month, 6 / 31 + 5 * 0.04);
  near(money.figures(now, { ...P, roomFree: 0 }).month, 6 / 31 + 5 * 0.04 + 10 * 0.22, 0.05);
});

test("the free container hours are used up once a month, not every day", () => {
  run(at("2027-01-10T10:00"), 5, { rooms: 5 }); // 25 hours: the whole gift
  const now = run(at("2027-01-11T10:00"), 2, { rooms: 5 });
  near(money.figures(now, P).today, 6 / 31 + 2 * 0.04 + 10 * 0.22, 0.05);
  near(money.figures(now, P).yesterday, 6 / 31 + 5 * 0.04, 0.05);
  const next = run(at("2027-02-01T10:00"), 2, { rooms: 5 });
  near(money.figures(next, P).today, 6 / 28 + 2 * 0.04, 0.02);
});

test("a gap in the looking is not counted as hours of containers", () => {
  const now = at("2027-01-10T10:00");
  money.rooms(now, 3);
  money.rooms(now + 6 * 3600, 3);
  near(money.figures(now + 6 * 3600, { ...P, roomFree: 0, fixed: 0 }).month, 3 * 0.25 * 0.22);
});

test("the credit counts every month, and what the portal said was used before", () => {
  run(at("2026-12-01T10:00"), 1);
  const now = run(at("2027-01-31T10:00"), 1);
  near(money.figures(now, P).total, 12.08, 0.05);
  near(money.figures(now, { ...P, used: 10 }).left, 77.92, 0.05);
});

test("one message a day, in the morning, from the second day", () => {
  assert.deepEqual(sent(run(at("2027-01-10T10:00"), 2)), []);
  run(at("2027-01-11T00:00"), 1, { on: false });
  assert.deepEqual(sent(at("2027-01-11T08:59")), []);
  const [text, ...more] = sent(at("2027-01-11T09:01"));
  assert.match(text, /\$0\.2\d yesterday \(office on 2\.\d h, containers 0\.0 h\), \$0\.\d\d of \$17 this month\. About \$99\.\d\d of the \$100/);
  assert.equal(more.length, 0);
  assert.deepEqual(sent(at("2027-01-11T09:06")), []);
  assert.equal(sent(at("2027-01-12T09:06")).length, 1);
});

test("each warning comes once, and again next month", () => {
  const p = { ...P, perMonth: 1, perDay: 0 };
  let now = run(at("2027-01-10T01:00"), 1);
  assert.deepEqual(sent(now, p), []);
  now = run(at("2027-01-10T03:00"), 7); // 0.19 + 8 h
  assert.match(sent(now, p)[0], /50% of the month's \$1/);
  assert.deepEqual(sent(now + 300, p), []);
  now = run(at("2027-01-10T11:00"), 9);
  assert.match(sent(now, p)[0], /80%/);
  now = run(at("2027-02-01T01:00"), 8);
  assert.match(sent(now, p)[0], /50%/);
});

test("an expensive day and a small credit are warned about", () => {
  const now = run(at("2027-01-10T01:00"), 4, { rooms: 5 });
  const texts = sent(now, { ...P, roomFree: 0, used: 90 });
  assert.match(texts[0], /today, much more than a normal day/);
  assert.match(texts[1], /credit is left\. When it is gone/);
  assert.deepEqual(sent(now + 300, { ...P, roomFree: 0, used: 90 }), []);
});

test("a message that could not be sent is tried again", () => {
  const now = run(at("2027-01-10T01:00"), 4, { rooms: 5 });
  const p = { ...P, roomFree: 0 };
  assert.equal(money.report(now, p).length, 1);
  assert.equal(money.report(now, p).length, 1);
});

test("a price with a typo falls back, and zero is a price", () => {
  assert.equal(prices({ VM_HOUR: "4 cents" }).vmHour, 0.04);
  assert.equal(prices({ VM_HOUR: "" }).vmHour, 0.04);
  assert.equal(prices({ FIXED_MONTH: "0" }).fixed, 0);
});
