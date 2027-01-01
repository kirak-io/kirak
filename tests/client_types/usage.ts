// Compiled by tests/test_docs/test_typescript.py with `tsc --strict`, never run: right calls must
// compile, and each line under @ts-expect-error must not. `api` is typed the way a client can use
// the generated file: the first call of an operation whose params fit gives the type of its data.
import type { KirakModels, KirakOperations, KirakPathOperations, KirakSchema } from "./expected";

type Calls<O extends keyof KirakOperations> = KirakOperations[O]["calls"];
type Params<C> = C extends { query: infer Q } ? Q : C extends { body: infer B } ? B : never;
type Data<C> = C extends { data: infer D } ? D : never;
type Second<C> = C extends readonly [unknown, infer S] ? S : never;

declare function api<O extends keyof KirakOperations>(
  operation: O, params: Params<Calls<O>[0]>): Data<Calls<O>[0]>;
declare function api<O extends keyof KirakOperations>(
  operation: O, params: Params<Second<Calls<O>>>): Data<Second<Calls<O>>>;

type Same<A, B> = (<T>() => T extends A ? 1 : 2) extends <T>() => T extends B ? 1 : 2 ? true : false;
declare function expectType<Expected>(): <Actual>(value: Actual, same: Same<Expected, Actual>) => void;

type Post = KirakModels["posts"]["Row"];
const format: KirakSchema["format"] = 1;
const code: KirakSchema["errorCode"] = "NOT_FOUND";

// Reads
expectType<Post[]>()(api("articles.fetch", { title__like: "%news%", limit: 20, status__in: ["draft"] }), true);
expectType<Post[]>()(api("articles.fetch", {}), true);
expectType<Partial<Post>[]>()(api("articles.fetch", { select: "id,title" }), true);
expectType<Post[]>()(api("articles.search", { search: "news" }), true);
expectType<{ count: number }>()(api("articles.count", { order: 3 }), true);
expectType<Record<string, number>>()(api("articles.count", { group_by: "status" }), true);
expectType<{ exists: boolean }>()(api("articles.exists", { created_at__between: ["2026-01-01", "2026-02-01"] }), true);
// @ts-expect-error a misspelled filter
api("articles.fetch", { titel: "news" });
// @ts-expect-error a value the field does not take
api("articles.fetch", { status: "gone" });
// @ts-expect-error a list where one value goes
api("articles.fetch", { title: ["a"] });
// @ts-expect-error order is the sort direction of a fetch, not the field of that name
api("articles.fetch", { order: 3 });
// @ts-expect-error a search needs its text
api("articles.search", { limit: 5 });
// @ts-expect-error no role reads the field, so it cannot be a filter
api("articles.fetch", { secret: "x" });
// @ts-expect-error an unknown operation
api("articles.fetchAll", {});

// Records
declare const post: Post;
expectType<string>()(post.title, true);
expectType<number | null>()(post.price, true);
expectType<string | null | undefined>()(post.notes, true);
// @ts-expect-error a field no role reads
post.secret;

// Writes
expectType<{ id: string }>()(api("articles.create", { data: { title: "a", path: "a" } }), true);
expectType<string[]>()(api("articles.create", { data: [{ title: "a", path: "a" }] }).inserted_ids, true);
expectType<string | string[]>()(api("articles.update", { where: { id: "1" }, data: { price: null } }).id, true);
expectType<string[]>()(api("articles.update", { data: [{ id: "1", title: "b" }] }).updated_ids, true);
expectType<{ id: string }>()(api("articles.upsert", { where: { path: "a" }, data: { title: "a" } }), true);
expectType<number>()(api("articles.delete", { id__in: ["1", "2"] }).deleted_count, true);
expectType<number>()(api("articles.restore", { where: { path: "a" } }).restored_count, true);
expectType<{ id: number }>()(api("logs.create", { data: { line: "a" } }), true);
// @ts-expect-error a create without a required field
api("articles.create", { data: { title: "a" } });
// @ts-expect-error a misspelled field
api("articles.create", { data: { title: "a", path: "a", pric: 1 } });
// @ts-expect-error a field Kirak sets
api("articles.create", { data: { title: "a", path: "a", id: "1" } });
// @ts-expect-error null in a required field
api("articles.update", { where: { id: "1" }, data: { title: null } });
// @ts-expect-error an update of one record names it in where
api("articles.update", { data: { title: "b" } });
// @ts-expect-error a bulk update names each record by its id
api("articles.update", { data: [{ title: "b" }] });
// @ts-expect-error a field that is not a key of the model
api("articles.upsert", { where: { title: "a" }, data: { path: "a" } });
// @ts-expect-error the model has no soft delete
api("logs.restore", { where: { id: 1 } });

// Module routes: the input is typed by where it goes, and a path with several methods is picked by its method
type Of<O extends keyof KirakOperations, M> = Extract<KirakOperations[O], { method: M }>["calls"][0];
type Inbox = Of<"notifications.inbox", "GET">;
expectType<{ user_id: number | string; email?: string | null }>()(api("auth.login", { email: "a" }), true);
expectType<{ user_id: string }>()({} as Inbox["query"], true);
expectType<{ count: number }>()({} as Of<"notifications.inbox", "POST">["body"], true);
expectType<{ prefix?: string; limit?: number }>()({} as Of<"storage.list", "GET">["query"], true);
expectType<{ user_id: string }>()({} as Of<"notifications.inbox.read-all", "PUT">["query"], true);
// @ts-expect-error a login without its email
api("auth.login", {});
// @ts-expect-error a value the param does not take
api("auth.login", { email: "a", flow: "tv" });
// @ts-expect-error a route that takes no input
type MeQuery = Of<"auth.me", "GET">["query"];

// Custom routes are allowed and untyped
expectType<unknown>()(api("reports.daily", { day: "2026-12-31", limit: 5 }), true);

// A path with a parameter is found by its name
type Named<N extends string> = { [K in keyof KirakPathOperations]:
  KirakPathOperations[K] extends infer O ? O extends { name: infer P } ? N extends P ? O : never : never : never
}[keyof KirakPathOperations];
expectType<"DELETE">()({} as Named<"auth.mfa.methods.7">["method"], true);
expectType<"GET" | "POST">()({} as Named<"integrations.github.proxy">["method"], true);
expectType<never>()({} as Named<"auth.mfa.unknown.7">, true);

export { code, format };
export type { MeQuery };
