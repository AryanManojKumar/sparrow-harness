/** What Azure costs, by Sparrow's own count, and when to say so on Discord.
 *  Azure does not promise a student subscription its real figures, so this
 *  multiplies hours it has seen by prices from wrangler.jsonc. An estimate:
 *  CREDIT_USED there corrects it against the portal. */
import { dayOf, monthOf } from "./hours.js";

const INDIA = 19_800;
const DAY = 86_400;
const MORNING = 9 * 3600;
/** Looks come every five minutes. After a longer gap nobody knows what ran. */
const GAP = 15 * 60;

const month = (day) => new Date(day * DAY * 1000).toISOString().slice(0, 7);
const daysIn = (day) => {
  const d = new Date(day * DAY * 1000);
  return new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 0)).getUTCDate();
};
const dollars = (n) => `$${n.toFixed(2)}`;
const number = (value, otherwise) => {
  const n = Number(value);
  return value !== undefined && value !== "" && n >= 0 && Number.isFinite(n) ? n : otherwise;
};

export const prices = (env) => ({
  vmHour: number(env.VM_HOUR, 0.04),
  roomHour: number(env.ROOM_HOUR, 0.22),
  roomFree: number(env.ROOM_FREE_HOURS, 25),
  fixed: number(env.FIXED_MONTH, 6),
  perMonth: number(env.MONTH_DOLLARS, 17),
  perDay: number(env.DAY_DOLLARS, 3),
  credit: number(env.CREDIT, 100),
  used: number(env.CREDIT_USED, 0),
});

export class Money {
  /** `sql` is the one `Hours` writes the office's hours to, in `spent`. */
  constructor(sql) {
    this.sql = sql;
    sql.exec("CREATE TABLE IF NOT EXISTS rooms (day INTEGER PRIMARY KEY, month TEXT, seconds INTEGER)");
    sql.exec("CREATE TABLE IF NOT EXISTS told (what TEXT PRIMARY KEY, value TEXT)");
  }

  #told(what) {
    return [...this.sql.exec("SELECT value FROM told WHERE what = ?", what)][0]?.value;
  }
  told(what, value) {
    this.sql.exec("INSERT OR REPLACE INTO told VALUES (?, ?)", what, String(value));
  }
  /** True the first time `what` has this `value`: for messages that would repeat. */
  once(what, value) {
    if (this.#told(what) === String(value)) return false;
    this.told(what, value);
    return true;
  }

  /** `open` containers are there now. */
  rooms(now, open) {
    if (!this.#told("first")) this.told("first", dayOf(now));
    const since = now - Number(this.#told("seen") ?? now);
    this.told("seen", now);
    if (open > 0 && since > 0) {
      this.sql.exec(
        "INSERT INTO rooms VALUES (?, ?, ?) ON CONFLICT(day) DO UPDATE SET seconds = seconds + excluded.seconds",
        dayOf(now), monthOf(now), open * Math.min(since, GAP));
    }
  }

  #hours(table, where, value) {
    return [...this.sql.exec(`SELECT COALESCE(SUM(seconds), 0) AS n FROM ${table} WHERE ${where} = ?`, value)][0].n / 3600;
  }

  /** From day `from` to day `to`, both counted, within one month. */
  #cost(from, to, p) {
    let vm = 0, before = 0, rooms = 0, fixed = 0;
    for (let d = from; d <= to; d++) {
      vm += this.#hours("spent", "day", d);
      rooms += this.#hours("rooms", "day", d);
      fixed += p.fixed / daysIn(d);
    }
    // The free hours of a month go to whatever ran first.
    for (let d = from - 1; month(d) === month(from); d--) before += this.#hours("rooms", "day", d);
    const paid = (h) => Math.max(0, h - p.roomFree);
    return vm * p.vmHour + (paid(before + rooms) - paid(before)) * p.roomHour + fixed;
  }

  figures(now, p) {
    const today = dayOf(now);
    const first = Number(this.#told("first") ?? today);
    let total = p.used, thisMonth = 0;
    for (let from = first; from <= today; ) {
      let to = from;
      while (to < today && month(to + 1) === month(from)) to++;
      thisMonth = this.#cost(from, to, p);
      total += thisMonth;
      from = to + 1;
    }
    const yesterday = today - 1 >= first ? this.#cost(today - 1, today - 1, p) : 0;
    return {
      total, month: thisMonth, today: this.#cost(today, today, p), yesterday, left: Math.max(0, p.credit - total),
      officeHours: this.#hours("spent", "day", today - 1), roomHours: this.#hours("rooms", "day", today - 1),
    };
  }

  /** What to say now, each once. The caller confirms with `told` what was sent. */
  report(now, p) {
    const f = this.figures(now, p);
    const today = dayOf(now);
    const out = [];
    const say = (what, value, text) => {
      if (this.#told(what) !== String(value)) out.push({ what, value, text });
    };
    const left = `About ${dollars(f.left)} of the $${p.credit} credit is left.`;
    const reached = p.perMonth ? [100, 80, 50].find((s) => f.month >= (p.perMonth * s) / 100) : 0;
    if (reached) {
      say("month", `${monthOf(now)} ${reached}`,
        `⚠️ Azure: ${reached}% of the month's $${p.perMonth} is spent (about ${dollars(f.month)}). ${left}`);
    }
    if (p.perDay && f.today >= p.perDay) {
      say("day", today, `⚠️ Azure: about ${dollars(f.today)} today, much more than a normal day. ${left}`);
    }
    const low = [5, 20].find((s) => p.credit && f.left <= (p.credit * s) / 100);
    if (low) {
      say("credit", low, `🔴 Azure: about ${dollars(f.left)} of the $${p.credit} credit is left. When it is gone, Azure switches Sparrow off.`);
    }
    if ((now + INDIA) % DAY >= MORNING && today > Number(this.#told("first") ?? today)) {
      say("daily", today,
        `☁️ Azure, by Sparrow's own count: about ${dollars(f.yesterday)} yesterday (office on ${f.officeHours.toFixed(1)} h, ` +
        `containers ${f.roomHours.toFixed(1)} h), ${dollars(f.month)} of $${p.perMonth} this month. ${left}`);
    }
    return out;
  }
}
