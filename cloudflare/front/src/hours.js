/** When the server is on, for how long, and whether it may be switched on. */
const INDIA = 19_800; // the day turns at midnight where the users are
const DAY = 86_400;
const WAKES_PER_VISITOR = 20;
/** Started this long ago and still not answering: something is wrong. */
export const SLOW = 6 * 60;
/** Without a sign of life for this long, no build can be running on it. */
export const LOST = 40 * 60;

export const dayOf = (now) => Math.floor((now + INDIA) / DAY);
export const monthOf = (now) => new Date((now + INDIA) * 1000).toISOString().slice(0, 7);

export class Hours {
  constructor(sql) {
    this.sql = sql;
    sql.exec("CREATE TABLE IF NOT EXISTS facts (name TEXT PRIMARY KEY, value INTEGER)");
    sql.exec("CREATE TABLE IF NOT EXISTS spent (day INTEGER PRIMARY KEY, month TEXT, seconds INTEGER)");
    sql.exec("CREATE TABLE IF NOT EXISTS visitors (who TEXT, day INTEGER, wakes INTEGER, PRIMARY KEY (who, day))");
  }

  #get(name) {
    return [...this.sql.exec("SELECT value FROM facts WHERE name = ?", name)][0]?.value ?? 0;
  }
  #set(name, value) {
    this.sql.exec("INSERT OR REPLACE INTO facts VALUES (?, ?)", name, value);
  }

  /** Add the time since the last look to the day it was spent on. */
  #count(now) {
    const from = this.#get("counted");
    if (!this.#get("on") || !from || now <= from) return;
    this.sql.exec(
      "INSERT INTO spent VALUES (?, ?, ?) ON CONFLICT(day) DO UPDATE SET seconds = seconds + excluded.seconds",
      dayOf(now), monthOf(now), now - from
    );
    this.#set("counted", now);
  }

  #used(now) {
    const sum = (where, v) =>
      [...this.sql.exec(`SELECT COALESCE(SUM(seconds), 0) AS n FROM spent WHERE ${where} = ?`, v)][0].n / 3600;
    return { day: sum("day", dayOf(now)), month: sum("month", monthOf(now)) };
  }

  #over(now, limits) {
    const used = this.#used(now);
    return used.month >= limits.month ? "month" : used.day >= limits.day ? "day" : "";
  }

  /** "start" means: the caller must now start it. */
  askToWake(who, now, limits) {
    const on = this.#get("on");
    if (on && now - on < SLOW) return "starting";
    const over = this.#over(now, limits);
    if (over) return over;
    this.sql.exec("DELETE FROM visitors WHERE day < ?", dayOf(now));
    this.sql.exec(
      "INSERT INTO visitors VALUES (?, ?, 1) ON CONFLICT(who, day) DO UPDATE SET wakes = wakes + 1", who, dayOf(now));
    const { wakes } = [...this.sql.exec("SELECT wakes FROM visitors WHERE who = ? AND day = ?", who, dayOf(now))][0];
    if (wakes > WAKES_PER_VISITOR) return "visitor";
    this.#count(now);
    this.#set("on", now);
    this.#set("counted", now);
    this.#set("alive", now);
    this.#set("failed", 0);
    return "start";
  }

  /** Azure would not start it, so no time is being spent. */
  failed(now) {
    this.#set("on", 0);
    this.#set("failed", now);
  }

  /** The server says how it is. Answers whether its hours are used up. */
  pulse(now, { busy, well }, limits) {
    if (!this.#get("on")) this.#set("on", now);
    if (!this.#get("counted")) this.#set("counted", now);
    this.#count(now);
    if (well) this.#set("alive", now);
    this.#set("busy", busy ? 1 : 0);
    return this.#over(now, limits) !== "";
  }

  /** What Azure says, every few minutes. Answers why it must be switched off, or "". */
  look(now, running, limits) {
    if (!running) {
      this.#count(now);
      this.#set("on", 0);
      this.#set("counted", 0);
      return "";
    }
    if (!this.#get("on")) {
      // Switched on by hand, or before this was watching.
      this.#set("on", now);
      this.#set("alive", now);
    }
    if (!this.#get("counted")) this.#set("counted", now);
    this.#count(now);
    const silent = now - this.#get("alive");
    if (silent > LOST) return "the server has been silent for too long";
    if (this.#over(now, limits) && !this.#get("busy") && silent > 10 * 60) return "the hours are used up";
    return "";
  }

  state(now, limits) {
    const on = this.#get("on");
    const over = this.#over(now, limits);
    const failed = this.#get("failed");
    return {
      state: on ? (now - on < SLOW ? "starting" : "slow") : over ? "closed"
        : failed && now - failed < 120 ? "failed" : "asleep",
      over, used: this.#used(now),
    };
  }
}
