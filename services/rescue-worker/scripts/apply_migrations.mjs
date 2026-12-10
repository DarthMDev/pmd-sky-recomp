#!/usr/bin/env node
/**
 * Idempotent D1 schema + column migration runner for SkyRecompiled rescue-worker.
 * Ordering for fresh and existing databases:
 *   1. Ensure base rescues table exists (without indexes referencing new columns).
 *   2. Add any missing migration columns (0001 and 0002).
 *   3. Backfill rescue_id and mail_id_hex in bounded batches from authentic EoS SOS passwords.
 *   4. Drop/recreate indexes only after columns and backfills are complete.
 */
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const workerRoot = path.resolve(__dirname, "..");

const WONDER_MAIL_CHARSET = "&67NPR89F0+#STXY45MCHJ-K12=%3Q@W";
const CHAR_MAP = new Map([...WONDER_MAIL_CHARSET].map((ch, idx) => [ch, idx]));

const RESCUE_BITS_SWAP = [
  13, 7, 25, 15, 4, 29, 42, 49, 8, 19, 45, 24, 14, 26, 27, 41,
  1, 32, 33, 34, 17, 51, 38, 0, 53, 10, 43, 31, 18, 35, 44, 23,
  39, 16, 28, 48, 11, 2, 36, 9, 50, 5, 40, 52, 46, 3, 30, 12,
  37, 20, 47, 22, 6, 21,
];

const WONDER_MAIL_ENCRYPTION_TABLE = new Uint8Array([
  0x2e, 0x75, 0x3f, 0x99, 0x09, 0x6c, 0xbc, 0x61, 0x7c, 0x2a, 0x96, 0x4a, 0xf4, 0x6d, 0x29, 0xfa,
  0x90, 0x14, 0x9d, 0x33, 0x6f, 0xcb, 0x49, 0x3c, 0x48, 0x80, 0x7b, 0x46, 0x67, 0x01, 0x17, 0x59,
  0xb8, 0xfa, 0x70, 0xc0, 0x44, 0x78, 0x48, 0xfb, 0x26, 0x80, 0x81, 0xfc, 0xfd, 0x61, 0x70, 0xc7,
  0xfe, 0xa8, 0x70, 0x28, 0x6c, 0x9c, 0x07, 0xa4, 0xcb, 0x3f, 0x70, 0xa3, 0x8c, 0xd6, 0xff, 0xb0,
  0x7a, 0x3a, 0x35, 0x54, 0xe9, 0x9a, 0x3b, 0x61, 0x16, 0x41, 0xe9, 0xa3, 0x90, 0xa3, 0xe9, 0xee,
  0x0e, 0xfa, 0xdc, 0x9b, 0xd6, 0xfb, 0x24, 0xb5, 0x41, 0x9a, 0x20, 0xba, 0xb3, 0x51, 0x7a, 0x36,
  0x3e, 0x60, 0x0e, 0x3d, 0x02, 0xb0, 0x34, 0x57, 0x69, 0x81, 0xeb, 0x67, 0xf3, 0xeb, 0x8c, 0x47,
  0x93, 0xce, 0x2a, 0xaf, 0x35, 0xf4, 0x74, 0x87, 0x50, 0x2c, 0x39, 0x68, 0xbb, 0x47, 0x1a, 0x02,
  0xa3, 0x93, 0x64, 0x2e, 0x8c, 0xad, 0xb1, 0xc4, 0x61, 0x04, 0x5f, 0xbd, 0x59, 0x21, 0x1c, 0xe7,
  0x0e, 0x29, 0x26, 0x97, 0x70, 0xa9, 0xcd, 0x18, 0xa3, 0x7b, 0x74, 0x70, 0x96, 0xde, 0xa6, 0x72,
  0xdd, 0x13, 0x93, 0xaa, 0x90, 0x6c, 0xa7, 0xb5, 0x76, 0x2f, 0xa8, 0x7a, 0xc8, 0x81, 0x06, 0xbb,
  0x85, 0x75, 0x11, 0x0c, 0xd2, 0xd1, 0xc9, 0xf8, 0x81, 0x70, 0xee, 0xc8, 0x71, 0x53, 0x3d, 0xaf,
  0x76, 0xcb, 0x0d, 0xc1, 0x56, 0x28, 0xe8, 0x3c, 0x61, 0x64, 0x4b, 0xb8, 0xef, 0x3b, 0x41, 0x09,
  0x72, 0x07, 0x50, 0xad, 0xf3, 0x2e, 0x5c, 0x43, 0xff, 0xc3, 0xb3, 0x32, 0x7a, 0x3e, 0x9c, 0xa3,
  0xc2, 0xab, 0x10, 0x60, 0x99, 0xfb, 0x08, 0x8a, 0x90, 0x57, 0x8a, 0x7f, 0x61, 0x90, 0x21, 0x88,
  0x55, 0xe8, 0xfc, 0x4b, 0x0d, 0x4a, 0x7a, 0x48, 0xc9, 0xb0, 0xc7, 0xa6, 0xd0, 0x04, 0x7e, 0x05,
]);

export function decodeSosIdentity(rawPassword) {
  const clean = String(rawPassword || "").replace(/\s+/g, "").toUpperCase();
  if (clean.length !== 54) return null;
  const buf = new Uint8Array(34);
  for (let i = 0; i < 54; i++) {
    const val = CHAR_MAP.get(clean[RESCUE_BITS_SWAP[i]]);
    if (val === undefined) return null;
    for (let b = 0; b < 5; b++) {
      if ((val >> b) & 1) {
        const bitPos = i * 5 + b;
        buf[bitPos >> 3] |= 1 << (bitPos & 7);
      }
    }
  }
  const k = buf[0];
  const plain = buf.slice(1, 33);
  const period = ((k & 0xf) + (k >> 4) + 8) & 0xff;
  const step = (k & 1) !== 0 ? 1 : -1;
  for (let i = 0; i < 32; i++) {
    const idx = (k + (i % period) * step) & 0xff;
    plain[i] = (plain[i] - WONDER_MAIL_ENCRYPTION_TABLE[idx]) & 0xff;
  }
  let acc = 0;
  for (let i = 0; i < 32; i++) {
    acc = (acc + plain[i] + (i + 1)) & 0xff;
  }
  if (acc !== k) return null;

  let bitPos = 0;
  const readNum = (n) => {
    let v = 0;
    for (let b = 0; b < n; b++) {
      if ((plain[bitPos >> 3] >> (bitPos & 7)) & 1) v |= 1 << b;
      bitPos++;
    }
    return v >>> 0;
  };
  const mailType = readNum(4);
  if (mailType !== 1 && mailType !== 4 && mailType !== 5) return null;
  readNum(7); // dungeonId
  readNum(7); // floor
  if (mailType === 1) readNum(24); // dungeonSeed
  let mailId = 0n;
  for (let b = 0; b < 64; b++) {
    if ((plain[bitPos >> 3] >> (bitPos & 7)) & 1) mailId |= 1n << BigInt(b);
    bitPos++;
  }
  const revivesLeft = readNum(4);
  return {
    mailIdHex: mailId.toString(16).padStart(16, "0"),
    rescueIdLo32: Number(mailId & 0xffffffffn),
    revivesLeft,
  };
}

export function decodeSosRescueId(rawPassword) {
  const ident = decodeSosIdentity(rawPassword);
  return ident ? ident.rescueIdLo32 : null;
}

function escapeSqlString(value) {
  return String(value).replace(/'/g, "''");
}

export function backfillLegacyRescueIds(execSql, { batchSize = 100 } = {}) {
  let updatedCount = 0;

  // Pass 1: Backfill rows marked with rescue_id < 0 in bounded batches ordered by id.
  while (true) {
    const res = execSql(
      `SELECT id, status, sos_password FROM rescues WHERE rescue_id < 0 ORDER BY id LIMIT ${batchSize};`
    );
    const batch = res?.[0]?.results ?? [];
    if (batch.length === 0) break;

    for (const row of batch) {
      const ident = decodeSosIdentity(row.sos_password);
      const safeRowId = escapeSqlString(row.id);
      if (!ident) {
        if (row.status === "completed" || row.status === "expired") {
          execSql(
            `UPDATE rescues SET rescue_id = 0 WHERE id = '${safeRowId}' AND rescue_id < 0;`
          );
          updatedCount++;
          continue;
        }
        if (row.status === "open" || row.status === "claimed") {
          execSql(
            `UPDATE rescues SET rescue_id = 0, status = 'expired', claim_token = NULL, claim_expires_at = NULL, rescuer_team_name = NULL WHERE id = '${safeRowId}' AND rescue_id < 0 AND status IN ('open', 'claimed');`
          );
          updatedCount++;
          continue;
        }
        throw new Error(`Cannot backfill rescue_id for row ${row.id}: invalid SOS password`);
      }
      execSql(
        `UPDATE rescues SET rescue_id = ${ident.rescueIdLo32}, mail_id_hex = '${ident.mailIdHex}', revives_left = ${ident.revivesLeft} WHERE id = '${safeRowId}' AND rescue_id < 0;`
      );
      updatedCount++;
    }
  }

  // Pass 2: Backfill rows missing mail_id_hex or active legacy rows stuck at DEFAULT 0.
  let lastId = null;
  while (true) {
    const cursorFilter = lastId === null ? "" : ` AND id > '${escapeSqlString(lastId)}'`;
    const res = execSql(
      `SELECT id, status, rescue_id, mail_id_hex, sos_password FROM rescues WHERE (mail_id_hex IS NULL OR (rescue_id = 0 AND status IN ('open', 'claimed')))${cursorFilter} ORDER BY id LIMIT ${batchSize};`
    );
    const batch = res?.[0]?.results ?? [];
    if (batch.length === 0) break;

    for (const row of batch) {
      lastId = String(row.id);
      const ident = decodeSosIdentity(row.sos_password);
      if (!ident) {
        if (row.status === "completed" || row.status === "expired") {
          continue;
        }
        if (row.status === "open" || row.status === "claimed") {
          const safeRowId = escapeSqlString(row.id);
          execSql(
            `UPDATE rescues SET status = 'expired', claim_token = NULL, claim_expires_at = NULL, rescuer_team_name = NULL WHERE id = '${safeRowId}' AND status IN ('open', 'claimed');`
          );
          updatedCount++;
          continue;
        }
        throw new Error(`Cannot backfill mail_id_hex for row ${row.id}: invalid SOS password`);
      }
      if (row.mail_id_hex !== ident.mailIdHex || row.rescue_id !== ident.rescueIdLo32) {
        const safeRowId = escapeSqlString(row.id);
        execSql(
          `UPDATE rescues SET rescue_id = ${ident.rescueIdLo32}, mail_id_hex = '${ident.mailIdHex}', revives_left = ${ident.revivesLeft} WHERE id = '${safeRowId}';`
        );
        updatedCount++;
      }
    }
  }

  return updatedCount;
}

export function migrateDatabase(execSql, { batchSize = 100 } = {}) {
  // 1. Ensure base rescues table exists before any index or column migration.
  const schemaSql = fs.readFileSync(path.join(workerRoot, "schema.sql"), "utf8");
  const createTableMatch = schemaSql.match(/CREATE TABLE IF NOT EXISTS rescues\s*\([\s\S]*?\);/i);
  if (!createTableMatch) {
    throw new Error("Could not locate CREATE TABLE rescues statement in schema.sql");
  }
  execSql(createTableMatch[0]);

  // 2. Inspect existing columns and add any missing migration columns safely.
  const colRes = execSql("SELECT name FROM pragma_table_info('rescues');");
  const existingCols = new Set(
    (colRes?.[0]?.results ?? []).map((row) => row.name)
  );

  const missingAlterStatements = [
    ["rescue_id", "ALTER TABLE rescues ADD COLUMN rescue_id INTEGER NOT NULL DEFAULT -1;"],
    ["mail_id_hex", "ALTER TABLE rescues ADD COLUMN mail_id_hex TEXT;"],
    ["rescuer_id_hex", "ALTER TABLE rescues ADD COLUMN rescuer_id_hex TEXT;"],
    ["revives_left", "ALTER TABLE rescues ADD COLUMN revives_left INTEGER NOT NULL DEFAULT 3;"],
    ["thank_you_password", "ALTER TABLE rescues ADD COLUMN thank_you_password TEXT;"],
    ["owner_token", "ALTER TABLE rescues ADD COLUMN owner_token TEXT;"],
    ["claim_token", "ALTER TABLE rescues ADD COLUMN claim_token TEXT;"],
  ];

  for (const [col, sql] of missingAlterStatements) {
    if (!existingCols.has(col)) {
      execSql(sql);
    }
  }

  // 3. Backfill legacy rows in bounded batches, then re-verify none remain before indexing.
  let backfilled = backfillLegacyRescueIds(execSql, { batchSize });
  const verifyRes = execSql("SELECT COUNT(*) AS remaining FROM rescues WHERE rescue_id < 0;");
  const remaining = Number(verifyRes?.[0]?.results?.[0]?.remaining ?? 0);
  if (remaining > 0) {
    backfilled += backfillLegacyRescueIds(execSql, { batchSize });
    const finalRes = execSql("SELECT COUNT(*) AS remaining FROM rescues WHERE rescue_id < 0;");
    const stillRemaining = Number(finalRes?.[0]?.results?.[0]?.remaining ?? 0);
    if (stillRemaining > 0) {
      throw new Error(
        `Aborting index creation: ${stillRemaining} row(s) still have rescue_id < 0`
      );
    }
  }

  // 4. Drop and recreate indexes only after columns and backfills are complete.
  const indexStatements = schemaSql
    .split(";")
    .map((s) => s.trim())
    .filter((s) => /^(CREATE\s+(UNIQUE\s+)?INDEX|DROP\s+INDEX)\b/i.test(s))
    .map((s) => `${s};`);

  if (indexStatements.length > 0) {
    execSql(indexStatements.join(" "));
  }

  return { backfilled };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const mode = process.argv.includes("--remote") ? "--remote" : "--local";
  const runWranglerSql = (command) => {
    const out = execFileSync(
      "npx",
      ["wrangler", "d1", "execute", "DB", mode, "--json", "--command", command],
      { cwd: workerRoot, encoding: "utf8" }
    );
    return JSON.parse(out);
  };
  const { backfilled } = migrateDatabase(runWranglerSql);
  console.log(`[d1:migrate] Database (${mode}) is up to date (backfilled ${backfilled} row(s)).`);
}
