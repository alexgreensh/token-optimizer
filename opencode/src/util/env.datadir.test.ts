/**
 * Tests for global data-dir resolution and project slugging.
 *
 * Origin: reported by @cawa0505 (data was written into the user's project
 * directory, polluting repos and preventing cross-project trend aggregation).
 * This implementation is independent; the tests pin the behaviours that review
 * of that report identified as risky.
 */
import { test, expect, afterEach } from "bun:test";
import { Database } from "bun:sqlite";
import { homedir, platform } from "node:os";
import { join } from "node:path";
import { mkdtempSync, mkdirSync, lstatSync, utimesSync, writeFileSync, existsSync, readFileSync, readdirSync, rmdirSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import {
  resolveDataDir,
  hashProjectDir,
  resolveConfig,
  platformDataDir,
  type HostContext,
} from "./env.js";
import { migrateLegacyDataDir, publish } from "./migrate.js";

const ENV_KEYS = ["TOKEN_OPTIMIZER_DATA_DIR", "XDG_DATA_HOME", "LOCALAPPDATA"];
const saved: Record<string, string | undefined> = {};
for (const k of ENV_KEYS) saved[k] = process.env[k];

afterEach(() => {
  for (const k of ENV_KEYS) {
    if (saved[k] === undefined) delete process.env[k];
    else process.env[k] = saved[k];
  }
});

// --- resolveDataDir: precedence -------------------------------------------

test("explicit config.dataDir beats the env var", () => {
  process.env.TOKEN_OPTIMIZER_DATA_DIR = "/from/env";
  expect(resolveDataDir({ dataDir: "/from/config" })).toBe("/from/config");
});

test("env var is used when config.dataDir is unset", () => {
  process.env.TOKEN_OPTIMIZER_DATA_DIR = "/from/env";
  expect(resolveDataDir({})).toBe("/from/env");
  expect(resolveDataDir()).toBe("/from/env");
});

test("blank values fall through to the platform default", () => {
  process.env.TOKEN_OPTIMIZER_DATA_DIR = "   ";
  const resolved = resolveDataDir({ dataDir: "  " });
  expect(resolved).not.toBe("   ");
  // Default is the platform location WITH the token-optimizer leaf applied.
  expect(resolved.endsWith("token-optimizer")).toBe(true);
});

test("platform default matches the real host and appends the leaf", () => {
  delete process.env.TOKEN_OPTIMIZER_DATA_DIR;
  delete process.env.XDG_DATA_HOME;
  const resolved = resolveDataDir({});
  if (platform() === "darwin") {
    expect(resolved).toBe(join(homedir(), "Library", "Application Support", "token-optimizer"));
  } else if (platform() === "win32") {
    expect(resolved.endsWith("token-optimizer")).toBe(true);
  } else {
    expect(resolved).toBe(join(homedir(), ".local", "share", "token-optimizer"));
  }
});

// --- every platform branch, forced, on whatever host runs this ------------
//
// These previously could not run: platform() was read inline, so on a mac the
// Windows and Linux branches shipped without ever executing once. HostContext
// is injectable precisely so that is no longer true.

const MAC: HostContext = { platform: "darwin", home: "/Users/alex", env: {}, sep: "/" };
const WIN: HostContext = { platform: "win32", home: "C:\\Users\\alex", env: {}, sep: "\\" };
const LINUX: HostContext = { platform: "linux", home: "/home/alex", env: {}, sep: "/" };

test("BRANCH darwin: Library/Application Support", () => {
  expect(platformDataDir(MAC)).toBe("/Users/alex/Library/Application Support");
});

test("BRANCH win32: LOCALAPPDATA wins, else AppData/Local", () => {
  expect(platformDataDir({ ...WIN, env: { LOCALAPPDATA: "D:\\AppData" } })).toBe("D:\\AppData");
  // Falls back when unset or blank rather than producing a bare/blank path.
  expect(platformDataDir(WIN)).toBe(join("C:\\Users\\alex", "AppData", "Local"));
  expect(platformDataDir({ ...WIN, env: { LOCALAPPDATA: "   " } })).toBe(
    join("C:\\Users\\alex", "AppData", "Local"),
  );
});

test("BRANCH linux: XDG_DATA_HOME wins, else ~/.local/share", () => {
  expect(platformDataDir({ ...LINUX, env: { XDG_DATA_HOME: "/xdg/data" } })).toBe("/xdg/data");
  expect(platformDataDir(LINUX)).toBe("/home/alex/.local/share");
  expect(platformDataDir({ ...LINUX, env: { XDG_DATA_HOME: "  " } })).toBe("/home/alex/.local/share");
});

test("BRANCH unknown platform falls back to the POSIX layout", () => {
  expect(platformDataDir({ ...LINUX, platform: "freebsd" })).toBe("/home/alex/.local/share");
});

test("BRANCH env override is read from the injected host, not the real process", () => {
  // Proves resolveDataDir consults host.env, so the branch tests above are
  // genuinely exercising the same path production uses.
  expect(resolveDataDir({}, { ...LINUX, env: { TOKEN_OPTIMIZER_DATA_DIR: "/injected" } })).toBe(
    "/injected",
  );
});

// --- resolveDataDir: explicit path is honored VERBATIM ---------------

test("an explicit dataDir is used exactly as typed, no leaf appended", () => {
  // The whole point: what the user types is where data goes.
  expect(resolveDataDir({ dataDir: "/data/token-optimizer" })).toBe("/data/token-optimizer");
  expect(resolveDataDir({ dataDir: ".opencode/token-optimizer" })).toBe(".opencode/token-optimizer");
});

test("a hidden/dotted leaf is reachable, not nested under token-optimizer", () => {
  // The exact request. The old force-append produced
  // `.token-optimizer/token-optimizer/`, so the dotted name was unreachable.
  expect(resolveDataDir({ dataDir: ".token-optimizer" })).toBe(".token-optimizer");
});

test("an explicit dataDir named anything else is left intact", () => {
  expect(resolveDataDir({ dataDir: "/foo/bar-token-optimizer" })).toBe("/foo/bar-token-optimizer");
  expect(resolveDataDir({ dataDir: "/srv/my-data" })).toBe("/srv/my-data");
  expect(resolveDataDir({ dataDir: "token-optimizer" })).toBe("token-optimizer");
});

// --- hashProjectDir --------------------------------------------------------

test("slug keeps a readable prefix derived from the project path", () => {
  expect(hashProjectDir("/Users/alex/my project")).toMatch(/^-Users-alex-my-project-[0-9a-f]{10}$/);
  expect(hashProjectDir("D:\\Code\\my app")).toMatch(/^D--Code-my-app-[0-9a-f]{10}$/);
});

test("slug is stable for the same input", () => {
  expect(hashProjectDir("/a/one")).toBe(hashProjectDir("/a/one"));
});

test("REGRESSION: punctuation variants must not collide onto one slug", () => {
  // The readable part collapses every non-alphanumeric to "-", so these three
  // share a prefix. projectSlug is the ONLY boundary between projects in a
  // shared global data dir, so a bare slug would let ~/clients/acme-corp read
  // ~/clients/acme.corp's checkpoints. The digest is what keeps them apart.
  const variants = ["/Users/alex/client-a", "/Users/alex/client.a", "/Users/alex/client_a"];
  const slugs = variants.map(hashProjectDir);
  expect(new Set(slugs).size).toBe(3);
});

test("slug contains no path separators", () => {
  for (const p of ["/a/b", "..\\..\\etc", "/x/../../y"]) {
    const slug = hashProjectDir(p);
    expect(slug).not.toContain("/");
    expect(slug).not.toContain("\\");
  }
});

test("empty input yields a named bucket, not an empty segment", () => {
  // "" would make join(base, slug) collapse back onto base, unscoping everything.
  expect(hashProjectDir("")).toMatch(/^unknown-project-[0-9a-f]{10}$/);
  expect(hashProjectDir("///")).toMatch(/^unknown-project-[0-9a-f]{10}$/);
  // Different "empty-ish" inputs still resolve to distinct buckets.
  expect(hashProjectDir("")).not.toBe(hashProjectDir("///"));
});

// --- resolveConfig wiring (H1: dataDir must not be dead code) --------------

test("resolveConfig carries opts.dataDir through to resolveDataDir", () => {
  const config = resolveConfig({ dataDir: "/opt/custom" });
  expect(config.dataDir).toBe("/opt/custom");
  expect(resolveDataDir(config)).toBe("/opt/custom");
});

test("resolveConfig leaves dataDir undefined when not supplied", () => {
  expect(resolveConfig({}).dataDir).toBeUndefined();
});

// --- migration (H2) --------------------------------------------------------

const SLUG = "-Users-alex-proj";

function seedLegacy(root: string, opts: { wal?: boolean } = {}): string {
  const project = join(root, "project");
  const legacy = join(project, "token-optimizer");
  mkdirSync(join(legacy, "sessions"), { recursive: true });
  writeFileSync(join(legacy, "trends.db"), "TRENDS");
  writeFileSync(join(legacy, "sessions", "abc.db"), "SESSION");
  if (opts.wal) {
    unmergedDatabase(join(legacy, "trends.db"), "TRENDS_ROW");
    unmergedDatabase(join(legacy, "sessions", "abc.db"), "SESSION_ROW");
  }
  return project;
}

/** A database whose only row is still in its log, as after a crash. */
function unmergedDatabase(path: string, row: string): void {
  const live = `${path}.live`;
  const db = new Database(live, { create: true });
  db.exec("PRAGMA journal_mode=WAL");
  db.exec("CREATE TABLE t (v TEXT)");
  db.exec("PRAGMA wal_checkpoint(TRUNCATE)");
  db.exec(`INSERT INTO t VALUES ('${row}')`);
  writeFileSync(path, readFileSync(live));
  writeFileSync(`${path}-wal`, readFileSync(`${live}-wal`));
  db.close();
  rmSync(live);
}

function rows(path: string): string[] {
  const db = new Database(path);
  try {
    return (db.query("SELECT v FROM t").all() as Array<{ v: string }>).map((row) => row.v);
  } finally {
    db.close();
  }
}

test("legacy project-local data is copied, not moved", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-"));
  const project = seedLegacy(root);
  const newBase = join(root, "global");

  expect(migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG)).toBe(true);
  expect(readFileSync(join(newBase, "token-optimizer", "trends.db"), "utf8")).toBe("TRENDS");
  // Originals survive so a bad migration stays recoverable.
  expect(existsSync(join(project, "token-optimizer", "trends.db"))).toBe(true);
});

test("REGRESSION: migrated sessions land where the scoped reader actually looks", () => {
  // The readers in restore.ts / resume-lean.ts always scan sessions/{slug}/,
  // because hashProjectDir never returns an empty slug. Migrating into a flat
  // sessions/ therefore copies files somewhere nothing ever reads: data loss
  // that reports itself as success. Assert reachability, not just arrival.
  const root = mkdtempSync(join(tmpdir(), "to-migrate-scoped-"));
  const project = seedLegacy(root);
  const newBase = join(root, "global");

  expect(migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG)).toBe(true);

  const readerPath = join(newBase, "token-optimizer", "sessions", SLUG, "abc.db");
  expect(existsSync(readerPath)).toBe(true);
  expect(readFileSync(readerPath, "utf8")).toBe("SESSION");
  // And specifically NOT stranded in the unscoped parent.
  expect(existsSync(join(newBase, "token-optimizer", "sessions", "abc.db"))).toBe(false);
});

test("REGRESSION: rows still in the log migrate with their database", () => {
  // Both stores run PRAGMA journal_mode=WAL, so committed-but-uncheckpointed
  // rows live in the -wal file. Copying only the .db silently drops them.
  const root = mkdtempSync(join(tmpdir(), "to-migrate-wal-"));
  const project = seedLegacy(root, { wal: true });
  const to = join(root, "global", "token-optimizer");

  expect(migrateLegacyDataDir(project, to, SLUG)).toBe(true);
  // One file holds everything: a log put beside it could meet another session's database.
  expect(existsSync(join(to, "trends.db-wal"))).toBe(false);
  expect(rows(join(to, "trends.db"))).toEqual(["TRENDS_ROW"]);
  expect(rows(join(to, "sessions", SLUG, "abc.db"))).toEqual(["SESSION_ROW"]);
  expect(existsSync(join(project, "token-optimizer", "trends.db-wal"))).toBe(true);
});

test("REGRESSION: a log without its database is neither replayed nor removed", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-orphan-"));
  const project = seedLegacy(root, { wal: true });
  const target = join(root, "global", "token-optimizer");
  mkdirSync(target, { recursive: true });
  writeFileSync(join(target, "trends.db-wal"), "ORPHAN");

  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(false);
  expect(existsSync(join(target, "trends.db"))).toBe(false);
  expect(readFileSync(join(target, "trends.db-wal"), "utf8")).toBe("ORPHAN");

  rmSync(join(target, "trends.db-wal"));
  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
  expect(rows(join(target, "trends.db"))).toEqual(["TRENDS_ROW"]);
});

/** A SQLite file whose header counts `counted` pages of 512 bytes and which holds `held`. */
function sqliteFile(counted: number, held: number): string {
  const file = Buffer.alloc(512 * held);
  file.write("SQLite format 3\0", 0, "latin1");
  file.writeUInt16BE(512, 16);
  file.writeUInt32BE(counted, 28);
  return file.toString("latin1");
}

test("REGRESSION: an empty or cut-short file at the new place is left alone, and looked at again", () => {
  // Empty is also how another session's database looks in its first moment.
  for (const found of ["", "SQLite for", sqliteFile(3, 2)]) {
    const root = mkdtempSync(join(tmpdir(), "to-migrate-damaged-"));
    const project = seedLegacy(root, { wal: true });
    const target = join(root, "global", "token-optimizer");
    mkdirSync(target, { recursive: true });
    writeFileSync(join(target, "trends.db"), found);

    expect(migrateLegacyDataDir(project, target, SLUG)).toBe(false);
    expect(readFileSync(join(target, "trends.db"), "utf8")).toBe(found);
    expect(rows(join(target, "sessions", SLUG, "abc.db"))).toEqual(["SESSION_ROW"]);

    rmSync(join(target, "trends.db"));
    expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
    expect(rows(join(target, "trends.db"))).toEqual(["TRENDS_ROW"]);
  }
});

test("REGRESSION: a real database at the new place is never replaced", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-real-"));
  const project = seedLegacy(root);
  const target = join(root, "global", "token-optimizer");
  mkdirSync(target, { recursive: true });
  const real = sqliteFile(2, 2);
  writeFileSync(join(target, "trends.db"), real);

  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true); // the session still moves
  expect(readFileSync(join(target, "trends.db"), "utf8")).toBe(real);
});

test("REGRESSION: a copy never replaces a database another process put there first", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-late-"));
  const [tmp, dest] = [join(root, "trends.db.tmp-1"), join(root, "trends.db")];
  writeFileSync(tmp, "COPY");
  expect(publish(tmp, dest)).toBe(1);
  writeFileSync(tmp, "LATE COPY");
  expect(publish(tmp, dest)).toBe(0);
  expect(readFileSync(dest, "utf8")).toBe("COPY");
  expect(existsSync(tmp)).toBe(false);
});

test("REGRESSION: a move that is only slow is never taken over, a dead one is", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-guard-"));
  const project = seedLegacy(root);
  const target = join(root, "global", "token-optimizer");
  const lock = join(target, ".migrate.lock");
  mkdirSync(lock, { recursive: true });
  const made = lstatSync(lock);
  writeFileSync(`${lock}.owned`, `${made.ino}:${made.mtimeMs}`); // just now, by a version with the guard
  const slow = new Database(join(target, ".migrate.guard"), { create: true });
  slow.exec("BEGIN IMMEDIATE");
  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(false);
  expect(existsSync(join(target, "trends.db"))).toBe(false);

  slow.close(); // as when its process ends
  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
  expect(readdirSync(target).filter((name) => name.startsWith(".migrate.lock"))).toEqual([]);
}, 20_000); // the refused move first waits out its 5 seconds, bun's own limit for a test

test("REGRESSION: a lock an older version took over is respected, whatever note is left beside it", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-note-"));
  const project = seedLegacy(root);
  const target = join(root, "global", "token-optimizer");
  const lock = join(target, ".migrate.lock");
  mkdirSync(lock, { recursive: true });
  const dead = lstatSync(lock);
  writeFileSync(`${lock}.owned`, `${dead.ino}:${dead.mtimeMs - 300_000}`); // the directory before this one

  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(false);
  expect(existsSync(lock)).toBe(true);
  expect(existsSync(join(target, "trends.db"))).toBe(false);

  utimesSync(lock, 1, 1); // abandoned by the older version too
  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
  expect(readdirSync(target).filter((name) => name.startsWith(".migrate.lock"))).toEqual([]);
});

test("REGRESSION: a linked database at the new place is judged by its content", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-link-real-"));
  const project = seedLegacy(root);
  const target = join(root, "global", "token-optimizer");
  mkdirSync(target, { recursive: true });
  const elsewhere = join(root, "elsewhere.db");
  writeFileSync(elsewhere, sqliteFile(9, 9));
  symlinkSync(elsewhere, join(target, "trends.db"));
  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
  expect(readFileSync(join(target, "trends.db"), "utf8")).toBe(sqliteFile(9, 9));
});

test("REGRESSION: a short database with a log beside it is a real one", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-pages-"));
  const project = seedLegacy(root);
  const target = join(root, "global", "token-optimizer");
  mkdirSync(target, { recursive: true });
  const live = sqliteFile(3, 2);
  writeFileSync(join(target, "trends.db"), live);
  writeFileSync(join(target, "trends.db-wal"), "PAGE 3");

  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true); // the session still moves
  expect(readFileSync(join(target, "trends.db"), "utf8")).toBe(live);
  expect(readFileSync(join(target, "trends.db-wal"), "utf8")).toBe("PAGE 3");
});

test("REGRESSION: while the move runs, its lock directory stays empty for older versions", () => {
  // They can only take over an empty one, and would never move anything after a rollback.
  const root = mkdtempSync(join(tmpdir(), "to-migrate-rollback-"));
  const project = seedLegacy(root);
  const target = join(root, "global", "token-optimizer");
  const lock = join(target, ".migrate.lock");
  const seen: string[][] = [];
  const warn = console.warn;
  console.warn = () => seen.push(readdirSync(target).filter((n) => n.startsWith(".migrate.lock")).sort(), readdirSync(lock));
  try {
    expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
  } finally {
    console.warn = warn;
  }
  expect(seen).toEqual([[".migrate.lock", ".migrate.lock.owned"], []]);
});

test("REGRESSION: one database that cannot be copied does not keep the others behind", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-one-"));
  const project = seedLegacy(root, { wal: true });
  const target = join(root, "global", "token-optimizer");
  const obstacle = join(target, "trends.db-wal");
  mkdirSync(obstacle, { recursive: true });

  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(false);
  expect(rows(join(target, "sessions", SLUG, "abc.db"))).toEqual(["SESSION_ROW"]);

  rmdirSync(obstacle);
  expect(migrateLegacyDataDir(project, target, SLUG)).toBe(true);
  expect(rows(join(target, "trends.db"))).toEqual(["TRENDS_ROW"]);
});

test("migration runs at most once and never clobbers newer data", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-once-"));
  const project = seedLegacy(root);
  const newBase = join(root, "global");
  expect(migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG)).toBe(true);

  writeFileSync(join(newBase, "token-optimizer", "trends.db"), "NEW");
  expect(migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG)).toBe(false);
  expect(readFileSync(join(newBase, "token-optimizer", "trends.db"), "utf8")).toBe("NEW");
});

test("no temp files survive a successful migration", () => {
  // Copies go to .tmp-<pid> then rename, so a crash leaves a stray temp rather
  // than a truncated DB that existsSync would later skip as "already done".
  const root = mkdtempSync(join(tmpdir(), "to-migrate-tmp-"));
  const project = seedLegacy(root, { wal: true });
  const newBase = join(root, "global");
  expect(migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG)).toBe(true);

  const to = join(newBase, "token-optimizer");
  const strays = readdirSync(to).filter((f) => f.includes(".tmp-"));
  expect(strays).toEqual([]);
  // And the cross-process lock directory is released.
  expect(existsSync(join(to, ".migrate.lock"))).toBe(false);
});

test("SECURITY: a symlinked database is skipped, not read through", () => {
  // A repo can ship token-optimizer/trends.db as a symlink to ~/.ssh/id_ed25519.
  // Migration runs unprompted on plugin init, so following that link would copy
  // an arbitrary file into the global data dir, and session copies land exactly
  // where the continuity readers scan.
  const root = mkdtempSync(join(tmpdir(), "to-migrate-link-"));
  const secret = join(root, "secret.txt");
  writeFileSync(secret, "PRIVATE KEY");

  const project = join(root, "project");
  const legacy = join(project, "token-optimizer");
  mkdirSync(join(legacy, "sessions"), { recursive: true });
  symlinkSync(secret, join(legacy, "trends.db"));
  symlinkSync(secret, join(legacy, "sessions", "leak.db"));

  const newBase = join(root, "global");
  migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG);

  const to = join(newBase, "token-optimizer");
  expect(existsSync(join(to, "trends.db"))).toBe(false);
  expect(existsSync(join(to, "sessions", SLUG, "leak.db"))).toBe(false);
});

test("SECURITY: a symlinked legacy directory is not traversed", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-linkdir-"));
  const elsewhere = join(root, "elsewhere");
  mkdirSync(elsewhere, { recursive: true });
  writeFileSync(join(elsewhere, "trends.db"), "NOT YOURS");

  const project = join(root, "project");
  mkdirSync(project, { recursive: true });
  symlinkSync(elsewhere, join(project, "token-optimizer"));

  const newBase = join(root, "global");
  expect(migrateLegacyDataDir(project, join(newBase, "token-optimizer"), SLUG)).toBe(false);
  expect(existsSync(join(newBase, "token-optimizer", "trends.db"))).toBe(false);
});

test("migration is a no-op with nothing to migrate and never throws", () => {
  const root = mkdtempSync(join(tmpdir(), "to-migrate-none-"));
  expect(migrateLegacyDataDir(join(root, "absent"), join(root, "global"), SLUG)).toBe(false);
  expect(migrateLegacyDataDir("", "", SLUG)).toBe(false);
  // A missing slug must not silently fall back to an unscoped write.
  expect(migrateLegacyDataDir(seedLegacy(mkdtempSync(join(tmpdir(), "to-migrate-noslug-"))), join(root, "g2"), "")).toBe(false);
});
