/** Materialize only Pi's CCB-owned native journals that have no assistant reply yet. */
import {
  closeSync, constants, fsyncSync, linkSync, lstatSync, openSync, readFileSync, realpathSync, renameSync,
  unlinkSync, writeFileSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { basename, dirname, resolve } from "node:path";

type Entry = { type: string; id?: string; version?: number; cwd?: string; message?: { role?: string } };
export type EmptyJournalManager = {
  getSessionId(): string;
  getSessionFile(): string | undefined;
  getHeader?(): Entry | null;
  getEntries?(): Entry[];
  _persist?(entry: Entry): void;
  flushed?: boolean;
};

const patched = new WeakMap<EmptyJournalManager, string>();

function journalText(header: Entry, entries: Entry[]): string {
  return [header, ...entries].map((entry) => JSON.stringify(entry) + "\n").join("");
}

function diskJournal(path: string): string | null {
  let info;
  try {
    info = lstatSync(path);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
  if (!info.isFile() || info.uid !== process.getuid?.() || info.nlink !== 1) {
    throw new Error("Pi journal ownership changed");
  }
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    return readFileSync(fd, "utf8");
  } finally {
    closeSync(fd);
  }
}

function replaceJournal(path: string, previous: string | null, next: string): void {
  const temporary = `${path}.${randomUUID()}.tmp`;
  const fd = openSync(temporary, "wx", 0o600);
  try {
    try {
      writeFileSync(fd, next, "utf8");
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    if (diskJournal(path) !== previous) throw new Error("Pi journal changed");
    if (previous === null) {
      linkSync(temporary, path);
      unlinkSync(temporary);
    } else {
      renameSync(temporary, path);
    }
    const directory = openSync(dirname(path), constants.O_RDONLY | constants.O_DIRECTORY);
    try {
      fsyncSync(directory);
    } finally {
      closeSync(directory);
    }
  } finally {
    try {
      unlinkSync(temporary);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
  }
}

function conversational(entry: Entry): boolean {
  return ["message", "custom_message", "compaction", "branch_summary"].includes(entry.type);
}

export function persistEmptyJournal(manager: EmptyJournalManager, sessionDir: string | undefined): void {
  const path = manager.getSessionFile();
  const id = manager.getSessionId();
  const header = manager.getHeader?.();
  const entries = manager.getEntries?.();
  const persist = manager._persist;
  if (!path || !sessionDir || !header || !entries || !persist || typeof manager.flushed !== "boolean"
      || entries.some(conversational) || patched.get(manager) === path) return;
  const directory = lstatSync(sessionDir);
  if (resolve(path) !== path || dirname(path) !== sessionDir || realpathSync(sessionDir) !== sessionDir
      || !directory.isDirectory() || directory.uid !== process.getuid?.() || directory.mode & 0o022
      || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(id)
      || !(basename(path) === `${id}.jsonl` || basename(path).endsWith(`_${id}.jsonl`))
      || header.type !== "session" || header.version !== 3 || header.id !== id || header.cwd !== process.cwd()) return;

  let disk = diskJournal(path);
  const initial = journalText(header, entries);
  // The manager has already loaded this exact prefix. Do not claim a journal
  // created or modified by a different session manager.
  if (disk !== null && !initial.startsWith(disk)) return;
  if (disk !== initial) replaceJournal(path, disk, initial);
  disk = initial;
  patched.set(manager, path);

  // Pi 0.73.x defers _persist until the first assistant entry, then appends
  // its entire in-memory journal. We already wrote its prefix. Publish the
  // first real turn atomically once, then hand writes back to Pi.
  manager._persist = (entry) => {
    if (manager.getSessionFile() !== path) {
      manager._persist = persist;
      patched.delete(manager);
      return persist.call(manager, entry);
    }
    const current = manager.getEntries!();
    if (current.some(conversational) && entry.message?.role !== "assistant") return;
    const next = journalText(header, current);
    replaceJournal(path, disk, next);
    disk = next;
    if (entry.message?.role === "assistant") {
      manager.flushed = true;
      manager._persist = persist;
      patched.delete(manager);
    }
  };
}
