import { DurableObject } from "cloudflare:workers";
import { Book } from "../../vault/src/book.js";
import { Hours } from "./hours.js";
import { Money } from "./money.js";

/** One copy, one thing at a time: two visitors cannot both start the server. */
export class Keeper extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.book = new Book(ctx.storage.sql);
    this.hours = new Hours(ctx.storage.sql);
    this.money = new Money(ctx.storage.sql);
  }
  admit(...a) { return this.book.admit(...a); }
  askToWake(...a) { return this.hours.askToWake(...a); }
  failed(...a) { return this.hours.failed(...a); }
  pulse(...a) { return this.hours.pulse(...a); }
  look(...a) { return this.hours.look(...a); }
  state(...a) { return this.hours.state(...a); }
  rooms(...a) { return this.money.rooms(...a); }
  once(...a) { return this.money.once(...a); }
  report(...a) { return this.money.report(...a); }
  told(...a) { return this.money.told(...a); }
}
