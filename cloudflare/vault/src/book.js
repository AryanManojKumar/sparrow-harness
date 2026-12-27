/** The ledger's tables. Apart from the Durable Object so it can be tested in Node. */
const DAY = 86_400;
const JOB_DAYS = 2;

export class Book {
  constructor(sql) {
    this.sql = sql;
    sql.exec("CREATE TABLE IF NOT EXISTS nonces (nonce TEXT PRIMARY KEY, until INTEGER)");
    sql.exec("CREATE TABLE IF NOT EXISTS used (claim TEXT PRIMARY KEY, kind TEXT, at INTEGER)");
    sql.exec("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, kind TEXT, at INTEGER)");
  }

  /**
   * Use a one-time number, and take one from the day's allowance if `kind` has
   * a limit. "ok", "replay" or "limit". The number is used up either way.
   */
  admit(nonce, until, now, kind = null, limit = 0) {
    this.sql.exec("DELETE FROM nonces WHERE until < ?", now);
    if (this.#one("SELECT 1 AS x FROM nonces WHERE nonce = ?", nonce)) return "replay";
    this.sql.exec("INSERT INTO nonces VALUES (?, ?)", nonce, until);
    if (!kind) return "ok";
    // The last 24 hours, not the calendar day: midnight would allow two days' worth.
    this.sql.exec("DELETE FROM used WHERE at <= ?", now - DAY);
    const { n } = this.#one("SELECT COUNT(*) AS n FROM used WHERE kind = ?", kind);
    if (n >= limit) return "limit";
    this.sql.exec("INSERT INTO used VALUES (?, ?, ?)", nonce, kind, now);
    return "ok";
  }

  /** Give one back: ElevenLabs refused it, so nothing was made. */
  refund(nonce) {
    this.sql.exec("DELETE FROM used WHERE claim = ?", nonce);
  }

  remember(id, kind, now) {
    this.sql.exec("DELETE FROM jobs WHERE at < ?", now - JOB_DAYS * DAY);
    this.sql.exec("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?)", id, kind, now);
  }

  /** Whether this vault started the job. Others on the account stay private. */
  knows(id, kind) {
    return !!this.#one("SELECT 1 AS x FROM jobs WHERE id = ? AND kind = ?", id, kind);
  }

  #one(query, ...args) {
    return [...this.sql.exec(query, ...args)][0];
  }
}
