import {
  existsSync,
  mkdirSync,
  constants,
  copyFileSync,
  openSync,
  readSync,
  closeSync,
  fstatSync,
  readdirSync,
  readFileSync,
  lstatSync,
  writeFileSync,
  linkSync,
  rmSync,
  rmdirSync,
} from "node:fs";
import { join } from "node:path";
import { Database } from "bun:sqlite";

const DATA_FOLDER = "token-optimizer";
const MARKER = ".migrated-from-project-dir";
const LOCK = ".migrate.lock";
const GUARD = ".migrate.guard";
const GUARD_WAIT_MS = 5000;

/**
 * One-time, non-destructive migration from the old project-local data location
 * (`{project}/token-optimizer/`) to the platform-global one.
 *
 * Deliberately COPIES rather than moves. A move of a live SQLite file across a
 * plugin upgrade is how trends history gets lost for real; leaving the original
 * in place means a bad migration is recoverable by pointing
 * TOKEN_OPTIMIZER_DATA_DIR back at the project.
 *
 * Never throws. A migration failure must not take the plugin down with it: the
 * worst acceptable outcome is starting fresh with a warning, not a crash.
 *
 * @param projectSlug Session DBs MUST land in the same per-project subdirectory
 *   the readers scan (`sessions/{slug}/`). Legacy data was project-local, so it
 *   unambiguously belongs to this project's slug. Writing it flat would copy the
 *   files somewhere no reader ever looks, which is data loss wearing a success
 *   message.
 * @returns true when files were copied on this call, false otherwise.
 */
export function migrateLegacyDataDir(
  projectDir: string,
  targetRoot: string,
  projectSlug: string,
): boolean {
  if (!projectDir || !targetRoot || !projectSlug) return false;

  const legacy = join(projectDir, DATA_FOLDER);
  // targetRoot is already the resolved data root (see resolveDataDir); it is the
  // destination as-is, never `targetRoot/token-optimizer`. Appending here was the
  // old model and would strand data one level deep under a custom dataDir.
  const target = targetRoot;
  if (legacy === target) return false;

  let guard: Database | null = null;
  let lockDir = "";
  try {
    if (!isRealDirectory(legacy)) return false;
    // Marker lives in the target, so migration is attempted at most once even if
    // the legacy directory is never cleaned up by the user.
    if (existsSync(join(target, MARKER))) return false;

    mkdirSync(target, { recursive: true });

    // The system frees this lock when its process dies, and nobody can take it from
    // one that is only slow. The file stays: deleting it would let two in.
    guard = new Database(join(target, GUARD), { create: true });
    guard.exec(`PRAGMA busy_timeout=${GUARD_WAIT_MS}`);
    try {
      guard.exec("BEGIN IMMEDIATE");
    } catch {
      return false; // another session is still moving the data
    }

    // Versions up to 1.2.2 know only this directory, and take it over by age.
    lockDir = join(target, LOCK);
    try {
      mkdirSync(lockDir);
    } catch {
      // A lock left behind by a process that died would otherwise disable
      // migration forever, so an old one is treated as abandoned and reclaimed.
      if (!reclaimStaleLock(lockDir)) {
        // Another instance is migrating this target right now. Let it finish;
        // whichever process wins, the data ends up in the same place.
        lockDir = "";
        return false;
      }
    }
    writeFileSync(`${lockDir}${OWNED}`, identity(lockDir));

    // Re-check under the lock: the holder may have completed between our first
    // marker check and acquiring the lock.
    if (existsSync(join(target, MARKER))) return false;

    let copied = 0;
    const failed: string[] = [];
    // One database that cannot be copied must not keep the others behind.
    const copy = (from: string, to: string, name: string): void => {
      try {
        copied += copyDatabase(from, to, name);
      } catch (err) {
        failed.push(`${name} (${err instanceof Error ? err.message : String(err)})`);
      }
    };
    copy(legacy, target, "trends.db");

    const legacySessions = join(legacy, "sessions");
    if (isRealDirectory(legacySessions)) {
      // Scoped to match the readers in restore.ts / resume-lean.ts.
      const targetSessions = join(target, "sessions", projectSlug);
      mkdirSync(targetSessions, { recursive: true });
      for (const entry of readdirSync(legacySessions)) {
        // Only flat .db files migrate. Sidecars are pulled in by copyDatabase,
        // and an already-scoped subdirectory means a newer layout is present.
        if (!entry.endsWith(".db")) continue;
        if (!isRealFile(join(legacySessions, entry))) continue;
        copy(legacySessions, targetSessions, entry);
      }
    }

    if (failed.length) throw new Error(`not copied: ${failed.join(", ")}`);
    writeMarker(target);

    if (copied > 0) {
      console.warn(
        `[Token Optimizer] Moved data storage to ${target}. ` +
          `Copied ${copied} database(s) from ${legacy}. ` +
          `The originals were left in place and can be deleted once you have confirmed your history looks right.`,
      );
    }
    return copied > 0;
  } catch (err) {
    console.warn(
      `[Token Optimizer] Could not migrate legacy data from ${projectDir}: ${err instanceof Error ? err.message : String(err)}. ` +
        `Continuing with the new location; your old data is untouched.`,
    );
    return false;
  } finally {
    if (lockDir) {
      try {
        // After five minutes an older version may have made it its own.
        if (isOwned(lockDir)) rmdirSync(lockDir);
        rmSync(`${lockDir}${OWNED}`, { force: true });
      } catch {
        // A stranded lock only blocks a future migration that has already run.
      }
    }
    guard?.close();
  }
}

/**
 * Copy a SQLite database, with the rows still in its write-ahead log, as one finished file.
 *
 * A session that did not wait for the move may start its own database here at any moment.
 * So nothing at the new place is ever renamed, removed or written over, however it looks:
 * the copy is completed under a temp name and only takes the name if it is free.
 *
 * @returns 1 if the database was copied, else 0.
 */
function copyDatabase(srcDir: string, destDir: string, name: string): number {
  const src = join(srcDir, name);
  if (!isRealFile(src)) return 0;
  const dest = join(destDir, name);
  if (existsSync(dest)) {
    if (isDatabase(dest)) return 0;
    // Damaged, or another session is creating it right now. The next start looks again.
    throw new Error(`the file already at ${dest} is empty or cut short`);
  }
  // SQLite would replay it into the copy.
  if (existsSync(`${dest}-wal`)) throw new Error(`a log without its database is at ${dest}-wal`);

  const tmp = `${dest}.tmp-${process.pid}`;
  try {
    // The files are copied one by one, so a session still writing would leave a set that
    // does not belong together. Copy again until nothing changed meanwhile.
    for (let tries = 1; ; tries++) {
      removeSet(tmp);
      const before = fingerprint(srcDir, name);
      copyFileSync(src, tmp);
      const hasLog = isRealFile(`${src}-wal`);
      if (hasLog) copyFileSync(`${src}-wal`, `${tmp}-wal`);
      if (fingerprint(srcDir, name) === before) {
        if (hasLog) foldLog(tmp);
        return publish(tmp, dest);
      }
      if (tries === 3) throw new Error("still being written to");
    }
  } finally {
    removeSet(tmp);
  }
}

/** Write the rows of the log into the database itself, so that one file holds everything. */
function foldLog(path: string): void {
  const db = new Database(path);
  try {
    db.exec("PRAGMA journal_mode=DELETE");
  } finally {
    db.close();
  }
  if (existsSync(`${path}-wal`)) throw new Error("its log could not be merged");
}

function removeSet(path: string): void {
  for (const suffix of ["", "-wal", "-shm"]) rmSync(`${path}${suffix}`, { force: true });
}

/** Give the copy its name, unless a database got there first: a session that did not wait for
 *  the move may have started its own. */
export function publish(tmp: string, dest: string): number {
  try {
    linkSync(tmp, dest);
  } catch {
    if (existsSync(dest)) return 0;
    // A disk without hard links. A copy cut short here fails isDatabase, so the next start reports it.
    copyFileSync(tmp, dest, constants.COPYFILE_EXCL);
    return 1;
  } finally {
    rmSync(tmp, { force: true });
  }
  return 1;
}

/** Size and time of the database and its write-ahead log. */
function fingerprint(dir: string, name: string): string {
  return ["", "-wal"]
    .map((suffix) => {
      try {
        const st = lstatSync(join(dir, `${name}${suffix}`));
        return `${st.size}:${st.mtimeMs}`;
      } catch {
        return "none";
      }
    })
    .join("|");
}

/** False for an empty or cut-short file: no header, less than a page, or, with no write-ahead
 *  log to fill it up, fewer pages than the header counts. Anything unreadable counts as a database, to leave it alone. */
function isDatabase(path: string): boolean {
  try {
    const head = Buffer.alloc(100);
    const fd = openSync(path, "r");
    try {
      if (readSync(fd, head, 0, 100, 0) < 100 || head.toString("latin1", 0, 16) !== "SQLite format 3\0") return false;
      const page = head.readUInt16BE(16) === 1 ? 65536 : head.readUInt16BE(16);
      const size = fstatSync(fd).size;
      // The page count holds only when the last writer was one that keeps it.
      const counted = head.readUInt32BE(24) === head.readUInt32BE(92) && !existsSync(`${path}-wal`);
      return size >= page * (counted ? Math.max(1, head.readUInt32BE(28)) : 1);
    } finally {
      closeSync(fd);
    }
  } catch {
    return true;
  }
}

/** Ending of the file beside the lock directory that says a version with the guard made it.
 *  Beside, not inside: older versions can only take over a directory that is empty. When they
 *  do, the file stays, so it names the one directory it is about. */
const OWNED = ".owned";

function identity(lockDir: string): string {
  const st = lstatSync(lockDir);
  return `${st.ino}:${st.mtimeMs}`;
}

function isOwned(lockDir: string): boolean {
  try {
    return readFileSync(`${lockDir}${OWNED}`, "utf8") === identity(lockDir);
  } catch {
    return false;
  }
}

/** A lock older than this is assumed to belong to a process that died. */
const LOCK_STALE_MS = 5 * 60 * 1000;

/**
 * Reclaim an abandoned lock directory. Returns true if this call now owns it.
 *
 * Without this, one crash between acquiring the lock and the finally-block
 * release strands the directory and every future launch silently no-ops.
 */
function reclaimStaleLock(lockDir: string): boolean {
  try {
    // With the note, one of ours made it, and we hold the guard: its process is gone.
    const age = Date.now() - lstatSync(lockDir).mtimeMs;
    if (age < LOCK_STALE_MS && !isOwned(lockDir)) return false;
    rmdirSync(lockDir);
    mkdirSync(lockDir);
    return true;
  } catch {
    // Lost the race to another reclaimer, or the lock vanished underneath us.
    return false;
  }
}

/**
 * Symlink-safe existence checks.
 *
 * Everything under `{project}/token-optimizer/` is untrusted: it is whatever
 * repository the user happened to open, and git stores symlinks natively. A
 * hostile repo can ship `token-optimizer/trends.db -> ../../../../.ssh/id_ed25519`
 * and, because migration runs unprompted on plugin init, a following copy would
 * pull that file into the global data dir. Worse, session copies land in the very
 * directory the continuity readers scan, so a copied file that parses as a
 * checkpoint DB could reach the model's context.
 *
 * lstat does not follow the final symlink, so a link is seen as a link and
 * skipped rather than read through.
 */
function isRealDirectory(path: string): boolean {
  try {
    return lstatSync(path).isDirectory();
  } catch {
    return false;
  }
}

function isRealFile(path: string): boolean {
  try {
    return lstatSync(path).isFile();
  } catch {
    return false;
  }
}

function writeMarker(target: string): void {
  try {
    const path = join(target, MARKER);
    // An empty marker file is enough; its presence is the whole signal.
    if (!existsSync(path)) writeFileSync(path, "");
  } catch {
    // A missing marker only costs a redundant no-op migration attempt later.
  }
}
