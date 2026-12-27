import { DurableObject } from "cloudflare:workers";
import { Book } from "./book.js";

/**
 * One copy exists in the world and it does one thing at a time, so two requests
 * arriving together cannot both take the last picture, or both use one number.
 */
export class Ledger extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.book = new Book(ctx.storage.sql);
  }
  admit(...a) { return this.book.admit(...a); }
  refund(...a) { return this.book.refund(...a); }
  remember(...a) { return this.book.remember(...a); }
  knows(...a) { return this.book.knows(...a); }
}
