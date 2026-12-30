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
  lstatSync,
  writeFileSync,
  linkSync,
  renameSync,
  rmSync,
  rmdirSync,
} from "node:fs";
import { join } from "node:path";

const DATA_FOLDER = "token-optimizer";
const MARKER = ".migrated-from-project-dir";
const LOCK = ".migrate.lock";

/** SQLite in WAL mode keeps committed-but-uncheckpointed rows in the sidecars.
 *  Copying only the .db silently drops whatever never got checkpointed.
 *  The .db goes last: once it exists the set counts as copied and is never retried,
 *  so a crash before its sidecars were in place would lose their rows for good. */
const SQLITE_SET = ["-wal", "-shm", ""];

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

  let lockDir = "";
  let claim = "";
  try {
    if (!isRealDirectory(legacy)) return false;
    // Marker lives in the target, so migration is attempted at most once even if
    // the legacy directory is never cleaned up by the user.
    if (existsSync(join(target, MARKER))) return false;

    mkdirSync(target, { recursive: true });

    // mkdir is atomic and fails with EEXIST if another process already holds the
    // lock, which makes it a usable cross-process claim without extra deps.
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

    claim = lockId(lockDir);
    const checkClaim = (): void => {
      if (!claim || lockId(lockDir) !== claim) throw new Error("another process took over");
    };

    // Re-check under the lock: the holder may have completed between our first
    // marker check and acquiring the lock.
    if (existsSync(join(target, MARKER))) return false;

    let copied = 0;
    const failed: string[] = [];
    // One database that cannot be copied must not keep the others behind.
    const copy = (from: string, to: string, name: string): void => {
      try {
        copied += copyDatabase(from, to, name, checkClaim);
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

    checkClaim();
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
    if (lockDir && claim && lockId(lockDir) === claim) {
      try {
        rmdirSync(lockDir);
      } catch {
        // A stranded lock only blocks a future migration that has already run.
      }
    }
  }
}

/**
 * Copy a SQLite database and its WAL sidecars as a set.
 *
 * Each file goes to a temp name first and is then renamed into place. rename is
 * atomic within a filesystem, so a crash mid-copy leaves a stray .tmp rather
 * than a truncated database that `existsSync` would later mistake for a
 * completed migration and skip forever.
 *
 * A process that slept past LOCK_STALE_MS may wake up here while another one has
 * finished and its database is in use. So `checkClaim` throws right before every
 * change at the new place unless the lock is still ours.
 *
 * @returns 1 if the main .db was copied, else 0.
 */
function copyDatabase(srcDir: string, destDir: string, name: string, checkClaim: () => void): number {
  // Skip the whole set if the destination DB is already there; a rerun must
  // never clobber data that is newer than the legacy copy.
  if (!isRealFile(join(srcDir, name))) return 0;
  const existing = join(destDir, name);
  if (existsSync(existing)) {
    if (isDatabase(existing)) return 0;
    // Cut short by an older version: set aside, never deleted.
    checkClaim();
    if (!setAside(existing)) return 0;
  }
  checkClaim();
  // With no database beside them these belong to an earlier try. SQLite would replay
  // them into the copy.
  for (const suffix of ["-wal", "-shm"]) rmSync(`${existing}${suffix}`, { force: true });

  // The files are copied one by one, so a session still writing would leave a set that
  // does not belong together. Copy again until nothing changed meanwhile.
  for (let tries = 1; ; tries++) {
    const before = fingerprint(srcDir, name);
    const mainTmp = copySet(srcDir, destDir, name, checkClaim);
    if (fingerprint(srcDir, name) === before) {
      return publish(mainTmp, existing, checkClaim);
    }
    rmSync(mainTmp, { force: true });
    if (tries === 3) throw new Error("still being written to");
  }
}

/** Give the copy its name, unless a database got there first: another process that took over
 *  our lock may have finished, and its database may hold newer rows. */
export function publish(tmp: string, dest: string, checkClaim: () => void): number {
  try {
    checkClaim();
    linkSync(tmp, dest);
  } catch (err) {
    if (existsSync(dest)) return 0;
    if ((err as NodeJS.ErrnoException).code === undefined) throw err; // not ours any more
    // A disk without hard links. A copy cut short here fails isDatabase, so the next start redoes it.
    copyFileSync(tmp, dest, constants.COPYFILE_EXCL);
    return 1;
  } finally {
    rmSync(tmp, { force: true });
  }
  return 1;
}

/** Move a damaged database out of the way. False when the file turns out to be a real one that
 *  another process put there after we looked: it goes back, the same file under the same name. */
export function setAside(path: string): boolean {
  const aside = `${path}.damaged-${Date.now()}`;
  renameSync(path, aside);
  if (!isDatabase(aside, `${path}-wal`)) return true;
  if (!existsSync(path)) renameSync(aside, path);
  return false;
}

/** Put the sidecars in place and the database under a temp name, which is returned. */
function copySet(srcDir: string, destDir: string, name: string, checkClaim: () => void): string {
  for (const suffix of SQLITE_SET) {
    const src = join(srcDir, `${name}${suffix}`);
    const dest = join(destDir, `${name}${suffix}`);
    if (!isRealFile(src)) {
      checkClaim();
      rmSync(dest, { force: true });
      continue;
    }
    const tmp = `${dest}.tmp-${process.pid}`;
    try {
      copyFileSync(src, tmp);
      if (suffix === "") return tmp;
      checkClaim();
      renameSync(tmp, dest);
    } catch (err) {
      try {
        rmSync(tmp, { force: true });
      } catch {
        /* best effort */
      }
      throw err;
    }
  }
  throw new Error("the database is gone");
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
function isDatabase(path: string, wal = `${path}-wal`): boolean {
  try {
    const head = Buffer.alloc(100);
    const fd = openSync(path, "r");
    try {
      if (readSync(fd, head, 0, 100, 0) < 100 || head.toString("latin1", 0, 16) !== "SQLite format 3\0") return false;
      const page = head.readUInt16BE(16) === 1 ? 65536 : head.readUInt16BE(16);
      const size = fstatSync(fd).size;
      // The page count holds only when the last writer was one that keeps it.
      const counted = head.readUInt32BE(24) === head.readUInt32BE(92) && !existsSync(wal);
      return size >= page * (counted ? Math.max(1, head.readUInt32BE(28)) : 1);
    } finally {
      closeSync(fd);
    }
  } catch {
    return true;
  }
}

/** A lock older than this is assumed to belong to a process that died. */
const LOCK_STALE_MS = 5 * 60 * 1000;

/** Tells our lock directory from one that another process made in its place. */
function lockId(lockDir: string): string {
  try {
    const st = lstatSync(lockDir);
    return `${st.ino}:${st.mtimeMs}`;
  } catch {
    return "";
  }
}

/**
 * Reclaim an abandoned lock directory. Returns true if this call now owns it.
 *
 * Without this, one crash between acquiring the lock and the finally-block
 * release strands the directory and every future launch silently no-ops.
 */
function reclaimStaleLock(lockDir: string): boolean {
  try {
    const age = Date.now() - lstatSync(lockDir).mtimeMs;
    if (age < LOCK_STALE_MS) return false;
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
