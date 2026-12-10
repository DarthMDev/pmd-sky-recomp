/**
 * services/rescue-worker/src/index.ts
 * Cloudflare Worker + D1 Backend for SkyRecompiled Online Friend Rescue Board.
 *
 * Implements the authentic 54-character Pokémon Mystery Dungeon: Explorers of Sky
 * SOS / A-OK / Thank-You Mail codec (verified against ARM9 0x0204DBA0 / 0x0205C2A4).
 */

export interface Env {
  DB: D1Database;
  ENVIRONMENT?: string;
  MAX_CLAIM_DURATION_HOURS?: string;
  MAX_OPEN_DURATION_HOURS?: string;
}

export interface ParsedRescueMail {
  mailType: number; // 1 = SOS, 4 = A-OK, 5 = THANK-YOU
  kind: number;     // Alias for mailType
  dungeonId: number;
  floor: number;
  dungeonSeed: number;
  mailIdHex: string;
  rescueIdLo32: number;
  revivesLeft: number;
  teamName: string;
  rewardParam: number;
  rewardItem: number;
  rescuerIdHex: string;
  versionFlags: number;
}

const MAX_BODY_BYTES = 8192;

const WONDER_MAIL_CHARSET_STR = "&67NPR89F0+#STXY45MCHJ-K12=%3Q@W";
const WONDER_MAIL_CHARSET = new Set(WONDER_MAIL_CHARSET_STR);
const CHAR_MAP = new Map<string, number>();
for (let i = 0; i < WONDER_MAIL_CHARSET_STR.length; i++) {
  CHAR_MAP.set(WONDER_MAIL_CHARSET_STR[i], i);
}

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

const VALID_STATUSES = new Set(["open", "claimed", "completed", "expired"]);

export function normalizePassword(pwd: string): string {
  // Strip whitespace/newlines while preserving '-' (valid charset symbol).
  return pwd.replace(/\s+/g, "").toUpperCase();
}

function isValidPassword(clean: string, expectedLen: number): boolean {
  if (clean.length !== expectedLen) return false;
  for (let i = 0; i < clean.length; i++) {
    if (!WONDER_MAIL_CHARSET.has(clean[i])) return false;
  }
  return true;
}

function computeRescueChecksum(plain: Uint8Array): number {
  let acc = 0;
  for (let i = 0; i < 32; i++) {
    acc = (acc + plain[i] + (i + 1)) & 0xff;
  }
  return acc;
}

function decryptRescuePayload(payload: Uint8Array, key: number): void {
  const k = key & 0xff;
  const period = ((k & 0xf) + (k >> 4) + 8) & 0xff;
  const step = (k & 1) !== 0 ? 1 : -1;
  for (let i = 0; i < 32; i++) {
    const idx = (k + (i % period) * step) & 0xff;
    payload[i] = (payload[i] - WONDER_MAIL_ENCRYPTION_TABLE[idx]) & 0xff;
  }
}

export function parseRescueMail(rawPassword: string): ParsedRescueMail | null {
  const clean = normalizePassword(rawPassword);
  if (!isValidPassword(clean, 54)) return null;

  const buf = new Uint8Array(34);
  for (let i = 0; i < 54; i++) {
    const ch = clean[RESCUE_BITS_SWAP[i]];
    const val = CHAR_MAP.get(ch);
    if (val === undefined) return null;
    for (let b = 0; b < 5; b++) {
      if ((val >> b) & 1) {
        const bitPos = i * 5 + b;
        buf[bitPos >> 3] |= 1 << (bitPos & 7);
      }
    }
  }

  const checksum = buf[0];
  const plain = buf.slice(1, 33);
  decryptRescuePayload(plain, checksum);

  if (computeRescueChecksum(plain) !== checksum) {
    return null;
  }

  let bitPos = 0;
  function readBitsNum(n: number): number {
    let val = 0;
    for (let b = 0; b < n; b++) {
      const bit = (plain[bitPos >> 3] >> (bitPos & 7)) & 1;
      if (bit) val |= 1 << b;
      bitPos++;
    }
    return val >>> 0;
  }
  function readBits64(): bigint {
    let val = 0n;
    for (let b = 0; b < 64; b++) {
      const bit = (plain[bitPos >> 3] >> (bitPos & 7)) & 1;
      if (bit) val |= 1n << BigInt(b);
      bitPos++;
    }
    return val;
  }

  const mailType = readBitsNum(4);
  if (mailType !== 1 && mailType !== 4 && mailType !== 5) return null;

  const dungeonId = readBitsNum(7);
  const floor = readBitsNum(7);
  let dungeonSeed = 0;
  if (mailType === 1) {
    dungeonSeed = readBitsNum(24);
  }
  const mailId = readBits64();
  const revivesLeft = readBitsNum(4);

  const nameBytes: number[] = [];
  for (let i = 0; i < 10; i++) {
    nameBytes.push(readBitsNum(8));
  }
  const nul = nameBytes.indexOf(0);
  const activeBytes = nul === -1 ? nameBytes : nameBytes.slice(0, nul);
  const teamName = activeBytes.map((b) => String.fromCharCode(b)).join("");

  let rewardParam = 0;
  let rewardItem = 0;
  if (mailType !== 1) {
    rewardParam = readBitsNum(10);
    rewardItem = readBitsNum(10);
  }
  const rescuerId = readBits64();
  const ver0 = readBitsNum(1);
  const ver1 = readBitsNum(1);
  const versionFlags = (ver1 << 1) | ver0;

  if (mailType !== 1 && (versionFlags & 2) !== 0) {
    const paramHi = readBitsNum(1);
    const itemHi = readBitsNum(1);
    rewardParam |= paramHi << 10;
    rewardItem |= itemHi << 10;
  }

  const mailIdHex = mailId.toString(16).padStart(16, "0");
  const rescuerIdHex = rescuerId.toString(16).padStart(16, "0");
  const rescueIdLo32 = Number(mailId & 0xffffffffn);

  return {
    mailType,
    kind: mailType,
    dungeonId,
    floor,
    dungeonSeed,
    mailIdHex,
    rescueIdLo32,
    revivesLeft,
    teamName,
    rewardParam,
    rewardItem,
    rescuerIdHex,
    versionFlags,
  };
}

function sanitizeRescueRow(row: Record<string, unknown>): Record<string, unknown> {
  const sanitized: Record<string, unknown> = { ...row };
  delete sanitized.friend_code;
  delete sanitized.owner_token;
  delete sanitized.claim_token;
  return sanitized;
}

type JsonBodyResult<T> = { ok: true; data: T } | { ok: false; status: number; message: string };

async function readJsonBody<T>(request: Request): Promise<JsonBodyResult<T>> {
  const contentLen = request.headers.get("Content-Length");
  if (contentLen && /^\d+$/.test(contentLen) && parseInt(contentLen, 10) > MAX_BODY_BYTES) {
    return { ok: false, status: 413, message: `Request body exceeds ${MAX_BODY_BYTES} byte limit` };
  }
  let text = "";
  try {
    text = await request.text();
  } catch {
    return { ok: false, status: 400, message: "Unable to read request body" };
  }
  if (new TextEncoder().encode(text).length > MAX_BODY_BYTES) {
    return { ok: false, status: 413, message: `Request body exceeds ${MAX_BODY_BYTES} byte limit` };
  }
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { ok: false, status: 400, message: "Invalid JSON request body" };
    }
    return { ok: true, data: parsed as T };
  } catch {
    return { ok: false, status: 400, message: "Invalid JSON request body" };
  }
}

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Authorization",
  "Content-Type": "application/json",
};

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: CORS_HEADERS,
  });
}

function errorResponse(message: string, status = 400): Response {
  return jsonResponse({ error: message, success: false }, status);
}

function resolveExpectedIdentity(row: {
  mail_id_hex?: string | null;
  rescue_id?: number | null;
  sos_password?: string | null;
}): { mailIdHex: string | null; rescueIdLo32: number | null } {
  if (typeof row.mail_id_hex === "string" && /^[0-9a-f]{16}$/i.test(row.mail_id_hex)) {
    const lo = Number(BigInt("0x" + row.mail_id_hex) & 0xffffffffn);
    return { mailIdHex: row.mail_id_hex.toLowerCase(), rescueIdLo32: lo };
  }
  if (typeof row.sos_password === "string") {
    const parsed = parseRescueMail(row.sos_password);
    if (parsed) {
      return { mailIdHex: parsed.mailIdHex, rescueIdLo32: parsed.rescueIdLo32 };
    }
  }
  return {
    mailIdHex: null,
    rescueIdLo32: typeof row.rescue_id === "number" ? row.rescue_id : null,
  };
}

async function expireStaleRescues(env: Env, now: number): Promise<void> {
  // 1. Revert expired claims back to 'open'
  await env.DB.prepare(
    `UPDATE rescues SET status = 'open', claim_expires_at = NULL, rescuer_team_name = NULL, claim_token = NULL, updated_at = ?
     WHERE status = 'claimed' AND claim_expires_at IS NOT NULL AND claim_expires_at < ?`
  )
    .bind(now, now)
    .run();

  // 2. Expire stale 'open' rescues older than MAX_OPEN_DURATION_HOURS (default 168h = 7d)
  const openHours = Math.max(1, parseInt(env.MAX_OPEN_DURATION_HOURS || "168", 10) || 168);
  const openCutoff = now - openHours * 3600;
  await env.DB.prepare(
    `UPDATE rescues SET status = 'expired', claim_expires_at = NULL, claim_token = NULL, rescuer_team_name = NULL, updated_at = ?
     WHERE status = 'open' AND created_at < ?`
  )
    .bind(now, openCutoff)
    .run();
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    if (request.method === "OPTIONS") {
      return new Response(null, { headers: CORS_HEADERS });
    }

    const url = new URL(request.url);
    const path = url.pathname;
    const now = Math.floor(Date.now() / 1000);

    try {
      // ───────────────────────────────────────────────────────────────────────
      // Health check
      // ───────────────────────────────────────────────────────────────────────
      if (path === "/health" || path === "/") {
        return jsonResponse({
          status: "healthy",
          service: "SkyRecompiled Online Rescue Board",
          codec: "eos-54char-v2",
          timestamp: now,
        });
      }

      // ───────────────────────────────────────────────────────────────────────
      // POST /v1/rescues (Submit SOS Request)
      // ───────────────────────────────────────────────────────────────────────
      if (path === "/v1/rescues" && request.method === "POST") {
        const bodyRes = await readJsonBody<{
          dungeon_id?: number;
          floor?: number;
          team_name?: string;
          client_species?: number;
          sos_password?: string;
          friend_code?: string;
          owner_token?: string;
        }>(request);
        if (!bodyRes.ok) {
          return errorResponse(bodyRes.message, bodyRes.status);
        }
        const body = bodyRes.data;

        if (typeof body.sos_password !== "string" || body.sos_password.length === 0) {
          return errorResponse("Missing required field: sos_password");
        }

        const cleanSos = normalizePassword(body.sos_password);
        if (!isValidPassword(cleanSos, 54)) {
          return errorResponse("Invalid SOS password: must be 54 characters from Explorers of Sky charset");
        }

        const sosInfo = parseRescueMail(cleanSos);
        if (!sosInfo || sosInfo.mailType !== 1) {
          return errorResponse("Invalid SOS password: checksum verification failed or not an SOS request");
        }

        if (body.dungeon_id !== undefined) {
          if (!Number.isInteger(body.dungeon_id) || body.dungeon_id !== sosInfo.dungeonId) {
            return errorResponse("SOS password metadata does not match submitted dungeon_id");
          }
        }
        if (body.floor !== undefined) {
          if (!Number.isInteger(body.floor) || body.floor !== sosInfo.floor) {
            return errorResponse("SOS password metadata does not match submitted floor");
          }
        }
        if (body.team_name !== undefined) {
          if (typeof body.team_name !== "string" || body.team_name.slice(0, 10) !== sosInfo.teamName) {
            return errorResponse("SOS password metadata does not match submitted team_name");
          }
        }
        const clientSpecies =
          typeof body.client_species === "number" && Number.isInteger(body.client_species) && body.client_species >= 0
            ? body.client_species
            : 0;

        const id = crypto.randomUUID();
        const providedOwnerToken =
          typeof body.owner_token === "string" &&
          body.owner_token.trim().length >= 8 &&
          body.owner_token.trim().length <= 64
            ? body.owner_token.trim()
            : null;
        const ownerToken = providedOwnerToken ?? crypto.randomUUID();
        const friendCode = typeof body.friend_code === "string" ? body.friend_code.slice(0, 20) : null;

        try {
          await env.DB.prepare(
            `INSERT INTO rescues (
              id, rescue_id, mail_id_hex, revives_left, dungeon_id, floor, team_name, client_species, sos_password,
              status, friend_code, owner_token, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)`
          )
            .bind(
              id,
              sosInfo.rescueIdLo32,
              sosInfo.mailIdHex,
              sosInfo.revivesLeft,
              sosInfo.dungeonId,
              sosInfo.floor,
              sosInfo.teamName,
              clientSpecies,
              cleanSos,
              friendCode,
              ownerToken,
              now,
              now
            )
            .run();
        } catch (insertErr: unknown) {
          const msg = insertErr instanceof Error ? insertErr.message : String(insertErr);
          if (/UNIQUE constraint failed|SQLITE_CONSTRAINT/i.test(msg)) {
            if (providedOwnerToken !== null) {
              const existing = await env.DB.prepare(
                `SELECT id, mail_id_hex, rescue_id, dungeon_id, floor, team_name, revives_left, owner_token, status
                 FROM rescues
                 WHERE status IN ('open', 'claimed')
                   AND (sos_password = ? OR (dungeon_id = ? AND floor = ? AND mail_id_hex = ?))
                 LIMIT 1`
              )
                .bind(cleanSos, sosInfo.dungeonId, sosInfo.floor, sosInfo.mailIdHex)
                .first<{
                  id: string;
                  mail_id_hex: string | null;
                  rescue_id: number;
                  dungeon_id: number;
                  floor: number;
                  team_name: string;
                  revives_left: number;
                  owner_token: string | null;
                  status: string;
                }>();
              if (existing && existing.owner_token === providedOwnerToken) {
                return jsonResponse(
                  {
                    success: true,
                    deduplicated: true,
                    id: existing.id,
                    mail_id_hex: existing.mail_id_hex ?? sosInfo.mailIdHex,
                    rescue_id: existing.rescue_id,
                    dungeon_id: existing.dungeon_id,
                    floor: existing.floor,
                    team_name: existing.team_name,
                    revives_left: existing.revives_left,
                    owner_token: existing.owner_token,
                    status: existing.status,
                    message: "Rescue request already posted!",
                  },
                  200
                );
              }
            }
            return errorResponse("An active rescue with this SOS identity already exists", 409);
          }
          throw insertErr;
        }

        return jsonResponse(
          {
            success: true,
            id,
            mail_id_hex: sosInfo.mailIdHex,
            rescue_id: sosInfo.rescueIdLo32,
            dungeon_id: sosInfo.dungeonId,
            floor: sosInfo.floor,
            team_name: sosInfo.teamName,
            revives_left: sosInfo.revivesLeft,
            owner_token: ownerToken,
            status: "open",
            message: "Rescue request posted successfully to the Pelipper Board!",
          },
          201
        );
      }

      // ───────────────────────────────────────────────────────────────────────
      // GET /v1/rescues (List Rescues)
      // ───────────────────────────────────────────────────────────────────────
      if (path === "/v1/rescues" && request.method === "GET") {
        await expireStaleRescues(env, now);

        const statusParam = url.searchParams.get("status") || "open";
        if (!VALID_STATUSES.has(statusParam)) {
          return errorResponse("Invalid status filter", 400);
        }

        const dungeonIdRaw = url.searchParams.get("dungeon_id");
        let parsedDungeonId: number | null = null;
        if (dungeonIdRaw !== null) {
          if (!/^\d+$/.test(dungeonIdRaw)) {
            return errorResponse("Invalid dungeon_id parameter", 400);
          }
          parsedDungeonId = parseInt(dungeonIdRaw, 10);
          if (parsedDungeonId < 0 || parsedDungeonId > 127) {
            return errorResponse("Invalid dungeon_id parameter", 400);
          }
        }

        const excludeIdRaw = url.searchParams.get("exclude_id");
        let excludeId: string | null = null;
        if (excludeIdRaw !== null && excludeIdRaw !== "") {
          if (!/^[a-f0-9-]{1,64}$/i.test(excludeIdRaw)) {
            return errorResponse("Invalid exclude_id parameter", 400);
          }
          excludeId = excludeIdRaw;
        }

        const limitRaw = url.searchParams.get("limit");
        const offsetRaw = url.searchParams.get("offset");
        if (limitRaw !== null && !/^\d+$/.test(limitRaw)) {
          return errorResponse("Invalid limit parameter", 400);
        }
        if (offsetRaw !== null && !/^\d+$/.test(offsetRaw)) {
          return errorResponse("Invalid offset parameter", 400);
        }
        const limit = Math.min(Math.max(parseInt(limitRaw || "50", 10), 1), 100);
        const offset = Math.max(parseInt(offsetRaw || "0", 10), 0);

        const whereClauses: string[] = ["status = ?"];
        const whereBindings: (string | number)[] = [statusParam];

        if (parsedDungeonId !== null) {
          whereClauses.push("dungeon_id = ?");
          whereBindings.push(parsedDungeonId);
        }
        if (excludeId !== null) {
          whereClauses.push("id != ?");
          whereBindings.push(excludeId);
        }

        const whereSql = whereClauses.join(" AND ");
        const countRow = await env.DB.prepare(`SELECT COUNT(*) AS total FROM rescues WHERE ${whereSql}`)
          .bind(...whereBindings)
          .first<{ total: number }>();
        const total = Number(countRow?.total ?? 0);

        const query = `SELECT * FROM rescues WHERE ${whereSql} ORDER BY created_at DESC LIMIT ? OFFSET ?`;
        const { results } = await env.DB.prepare(query)
          .bind(...whereBindings, limit, offset)
          .all();
        const sanitized = results.map((row) => sanitizeRescueRow(row as Record<string, unknown>));

        return jsonResponse({
          success: true,
          count: sanitized.length,
          total,
          limit,
          offset,
          has_more: offset + sanitized.length < total,
          rescues: sanitized,
        });
      }

      // ───────────────────────────────────────────────────────────────────────
      // Routes on /v1/rescues/:id
      // ───────────────────────────────────────────────────────────────────────
      const match = path.match(/^\/v1\/rescues\/([a-f0-9-]+)(\/([a-z-]+))?$/i);
      if (match) {
        const rescueId = match[1];
        const subAction = match[3]; // 'claim', 'unclaim', 'cancel', 'complete', 'thank-you', or undefined

        await expireStaleRescues(env, now);

        // GET /v1/rescues/:id
        if (!subAction && request.method === "GET") {
          const rescue = await env.DB.prepare("SELECT * FROM rescues WHERE id = ?").bind(rescueId).first();
          if (!rescue) {
            return errorResponse("Rescue not found", 404);
          }
          return jsonResponse({
            success: true,
            rescue: sanitizeRescueRow(rescue as Record<string, unknown>),
          });
        }

        // POST /v1/rescues/:id/claim
        if (subAction === "claim" && request.method === "POST") {
          const bodyRes = await readJsonBody<{ rescuer_team_name?: string }>(request);
          if (!bodyRes.ok) {
            return errorResponse(bodyRes.message, bodyRes.status);
          }
          const body = bodyRes.data;
          if (typeof body.rescuer_team_name !== "string" || body.rescuer_team_name.trim().length === 0) {
            return errorResponse("Missing required field: rescuer_team_name");
          }

          const hours = Math.max(1, parseInt(env.MAX_CLAIM_DURATION_HOURS || "24", 10) || 24);
          const claimExpires = now + hours * 3600;
          const rescuerTeam = body.rescuer_team_name.slice(0, 10);
          const claimToken = crypto.randomUUID();

          const updated = await env.DB.prepare(
            `UPDATE rescues
             SET status = 'claimed', rescuer_team_name = ?, claim_token = ?, claim_expires_at = ?, updated_at = ?
             WHERE id = ? AND (status = 'open' OR (status = 'claimed' AND claim_expires_at IS NOT NULL AND claim_expires_at < ?))
             RETURNING id, mail_id_hex, dungeon_id, floor, team_name, revives_left, sos_password`
          )
            .bind(rescuerTeam, claimToken, claimExpires, now, rescueId, now)
            .first<{
              id: string;
              mail_id_hex: string | null;
              dungeon_id: number;
              floor: number;
              team_name: string;
              revives_left: number;
              sos_password: string;
            }>();

          if (!updated) {
            return errorResponse("Rescue is already claimed or no longer available", 409);
          }

          return jsonResponse({
            success: true,
            id: rescueId,
            mail_id_hex: updated.mail_id_hex ?? null,
            dungeon_id: updated.dungeon_id,
            floor: updated.floor,
            team_name: updated.team_name,
            revives_left: updated.revives_left,
            sos_password: updated.sos_password,
            status: "claimed",
            claim_token: claimToken,
            claim_expires_at: claimExpires,
            message: `Rescue claimed by Team ${rescuerTeam}! You have ${hours} hours to complete the rescue.`,
          });
        }

        // POST /v1/rescues/:id/unclaim
        if (subAction === "unclaim" && request.method === "POST") {
          const bodyRes = await readJsonBody<{ claim_token?: string }>(request);
          if (!bodyRes.ok) {
            return errorResponse(bodyRes.message, bodyRes.status);
          }
          const body = bodyRes.data;
          if (typeof body.claim_token !== "string" || body.claim_token.length === 0) {
            return errorResponse("Missing required field: claim_token", 403);
          }

          const rescue = await env.DB.prepare(
            "SELECT id, status, claim_token FROM rescues WHERE id = ?"
          )
            .bind(rescueId)
            .first<{ id: string; status: string; claim_token: string | null }>();
          if (!rescue) {
            return errorResponse("Rescue not found", 404);
          }
          if (rescue.status !== "claimed") {
            return errorResponse("Rescue is not currently claimed", 409);
          }
          if (!rescue.claim_token || rescue.claim_token !== body.claim_token) {
            return errorResponse("Valid claim_token is required to release this claim", 403);
          }

          const res = await env.DB.prepare(
            `UPDATE rescues
             SET status = 'open', claim_token = NULL, claim_expires_at = NULL, rescuer_team_name = NULL, updated_at = ?
             WHERE id = ? AND status = 'claimed' AND claim_token = ?`
          )
            .bind(now, rescueId, body.claim_token)
            .run();

          if (res.meta.changes === 0) {
            return errorResponse("Rescue claim could not be released", 409);
          }

          return jsonResponse({
            success: true,
            id: rescueId,
            status: "open",
            message: "Rescue claim released back to the Pelipper Board.",
          });
        }

        // POST /v1/rescues/:id/cancel
        if (subAction === "cancel" && request.method === "POST") {
          const bodyRes = await readJsonBody<{ owner_token?: string }>(request);
          if (!bodyRes.ok) {
            return errorResponse(bodyRes.message, bodyRes.status);
          }
          const body = bodyRes.data;
          if (typeof body.owner_token !== "string" || body.owner_token.length === 0) {
            return errorResponse("Valid owner_token is required to cancel this rescue", 403);
          }

          const rescue = await env.DB.prepare(
            "SELECT id, status, owner_token FROM rescues WHERE id = ?"
          )
            .bind(rescueId)
            .first<{ id: string; status: string; owner_token: string | null }>();
          if (!rescue) {
            return errorResponse("Rescue not found", 404);
          }
          if (!rescue.owner_token || rescue.owner_token !== body.owner_token) {
            return errorResponse("Valid owner_token is required to cancel this rescue", 403);
          }
          if (rescue.status === "completed" || rescue.status === "expired") {
            return errorResponse(`Cannot cancel a ${rescue.status} rescue`, 409);
          }

          const res = await env.DB.prepare(
            `UPDATE rescues
             SET status = 'expired', claim_token = NULL, claim_expires_at = NULL, updated_at = ?
             WHERE id = ? AND status IN ('open', 'claimed') AND owner_token = ?`
          )
            .bind(now, rescueId, body.owner_token)
            .run();

          if (res.meta.changes === 0) {
            return errorResponse("Rescue could not be cancelled", 409);
          }

          return jsonResponse({
            success: true,
            id: rescueId,
            status: "expired",
            message: "SOS request removed from the Pelipper Board.",
          });
        }

        // POST /v1/rescues/:id/complete
        if (subAction === "complete" && request.method === "POST") {
          const bodyRes = await readJsonBody<{ aok_password?: string; claim_token?: string | null }>(request);
          if (!bodyRes.ok) {
            return errorResponse(bodyRes.message, bodyRes.status);
          }
          const body = bodyRes.data;
          if (typeof body.aok_password !== "string" || body.aok_password.length === 0) {
            return errorResponse("Missing required field: aok_password");
          }
          if (
            body.claim_token !== undefined &&
            body.claim_token !== null &&
            typeof body.claim_token !== "string"
          ) {
            return errorResponse("Invalid claim_token: expected string or null", 400);
          }

          const cleanAok = normalizePassword(body.aok_password);
          if (!isValidPassword(cleanAok, 54)) {
            return errorResponse("Invalid A-OK password: must be 54 characters from Explorers of Sky charset");
          }

          const aokInfo = parseRescueMail(cleanAok);
          if (!aokInfo || aokInfo.mailType !== 4) {
            return errorResponse("Invalid A-OK password: checksum verification failed or not an A-OK completion");
          }

          const rescue = await env.DB.prepare(
            "SELECT id, rescue_id, mail_id_hex, dungeon_id, floor, client_species, sos_password, aok_password, status, claim_token, claim_expires_at FROM rescues WHERE id = ?"
          )
            .bind(rescueId)
            .first<{
              id: string;
              rescue_id: number | null;
              mail_id_hex: string | null;
              dungeon_id: number;
              floor: number;
              client_species: number;
              sos_password: string;
              aok_password: string | null;
              status: string;
              claim_token: string | null;
              claim_expires_at: number | null;
            }>();

          if (!rescue) {
            return errorResponse("Rescue not found", 404);
          }
          if (rescue.status === "expired") {
            return errorResponse("Rescue has expired", 409);
          }

          const expected = resolveExpectedIdentity(rescue);
          if (
            aokInfo.dungeonId !== rescue.dungeon_id ||
            aokInfo.floor !== rescue.floor ||
            (expected.mailIdHex !== null
              ? aokInfo.mailIdHex !== expected.mailIdHex
              : expected.rescueIdLo32 === null || aokInfo.rescueIdLo32 !== expected.rescueIdLo32)
          ) {
            return errorResponse("A-OK password does not match this rescue mission's identity, dungeon, or floor");
          }

          // Idempotent retry when already completed with identical A-OK and matching participant claim_token.
          if (rescue.status === "completed") {
            if (rescue.claim_token && body.claim_token !== rescue.claim_token) {
              return errorResponse("Valid claim_token is required to confirm completion", 403);
            }
            if (rescue.aok_password === cleanAok) {
              return jsonResponse({
                success: true,
                already_completed: true,
                id: rescueId,
                mail_id_hex: expected.mailIdHex ?? aokInfo.mailIdHex,
                rescue_id: aokInfo.rescueIdLo32,
                rescuer_id_hex: aokInfo.rescuerIdHex,
                status: "completed",
                message: "A-OK Mail already recorded.",
              });
            }
            return errorResponse("Rescue is already completed", 409);
          }

          if (
            rescue.status === "claimed" &&
            rescue.claim_token &&
            (rescue.claim_expires_at ?? 0) >= now &&
            body.claim_token !== rescue.claim_token
          ) {
            return errorResponse("Valid claim_token is required to complete a claimed rescue", 403);
          }

          const allowLegacyNullClaimToken =
            rescue.status === "claimed" && rescue.claim_token === null ? 1 : 0;
          const res = await env.DB.prepare(
            `UPDATE rescues
             SET status = 'completed', aok_password = ?, rescuer_id_hex = ?, updated_at = ?
             WHERE id = ?
               AND (
                 status = 'open'
                 OR (status = 'claimed' AND claim_expires_at IS NOT NULL AND claim_expires_at < ?)
                 OR (status = 'claimed' AND ((claim_token IS NULL AND ? = 1) OR claim_token = ?))
               )`
          )
            .bind(
              cleanAok,
              aokInfo.rescuerIdHex,
              now,
              rescueId,
              now,
              allowLegacyNullClaimToken,
              body.claim_token ?? null
            )
            .run();

          if (res.meta.changes === 0) {
            const current = await env.DB.prepare("SELECT * FROM rescues WHERE id = ?")
              .bind(rescueId)
              .first<{
                status: string;
                claim_token: string | null;
                aok_password: string | null;
                mail_id_hex: string | null;
                rescue_id: number | null;
              }>();
            if (current && current.status === "completed") {
              if (current.claim_token && body.claim_token !== current.claim_token) {
                return errorResponse("Valid claim_token is required to confirm completion", 403);
              }
              if (current.aok_password === cleanAok) {
                return jsonResponse({
                  success: true,
                  already_completed: true,
                  id: rescueId,
                  mail_id_hex: current.mail_id_hex ?? aokInfo.mailIdHex,
                  rescue_id: aokInfo.rescueIdLo32,
                  rescuer_id_hex: aokInfo.rescuerIdHex,
                  status: "completed",
                  message: "A-OK Mail already recorded.",
                });
              }
            }
            return errorResponse("Rescue is already completed or unavailable", 409);
          }

          return jsonResponse({
            success: true,
            id: rescueId,
            mail_id_hex: expected.mailIdHex ?? aokInfo.mailIdHex,
            rescue_id: aokInfo.rescueIdLo32,
            rescuer_id_hex: aokInfo.rescuerIdHex,
            status: "completed",
            message: "A-OK Mail accepted! The fallen team can now be revived.",
          });
        }

        // POST /v1/rescues/:id/thank-you
        if (subAction === "thank-you" && request.method === "POST") {
          const bodyRes = await readJsonBody<{ thank_you_password?: string; owner_token?: string }>(request);
          if (!bodyRes.ok) {
            return errorResponse(bodyRes.message, bodyRes.status);
          }
          const body = bodyRes.data;
          if (typeof body.thank_you_password !== "string" || body.thank_you_password.length === 0) {
            return errorResponse("Missing required field: thank_you_password");
          }

          const cleanTy = normalizePassword(body.thank_you_password);
          if (!isValidPassword(cleanTy, 54)) {
            return errorResponse("Invalid Thank-You password: must be 54 characters from Explorers of Sky charset");
          }

          const tyInfo = parseRescueMail(cleanTy);
          if (!tyInfo || tyInfo.mailType !== 5) {
            return errorResponse("Invalid Thank-You password: checksum verification failed or not a Thank-You mail");
          }

          const rescue = await env.DB.prepare(
            "SELECT id, rescue_id, mail_id_hex, rescuer_id_hex, dungeon_id, floor, client_species, sos_password, status, owner_token, thank_you_password FROM rescues WHERE id = ?"
          )
            .bind(rescueId)
            .first<{
              id: string;
              rescue_id: number | null;
              mail_id_hex: string | null;
              rescuer_id_hex: string | null;
              dungeon_id: number;
              floor: number;
              client_species: number;
              sos_password: string;
              status: string;
              owner_token: string | null;
              thank_you_password: string | null;
            }>();

          if (!rescue) {
            return errorResponse("Rescue not found", 404);
          }
          if (rescue.status !== "completed") {
            return errorResponse("Rescue must be completed before submitting Thank-You mail", 409);
          }
          if (!rescue.owner_token || typeof body.owner_token !== "string" || body.owner_token !== rescue.owner_token) {
            return errorResponse("Valid owner_token is required to submit Thank-You mail", 403);
          }

          const expected = resolveExpectedIdentity(rescue);
          if (
            tyInfo.dungeonId !== rescue.dungeon_id ||
            tyInfo.floor !== rescue.floor ||
            (expected.mailIdHex !== null
              ? tyInfo.mailIdHex !== expected.mailIdHex
              : expected.rescueIdLo32 === null || tyInfo.rescueIdLo32 !== expected.rescueIdLo32) ||
            (rescue.rescuer_id_hex !== null &&
              tyInfo.rescuerIdHex !== rescue.rescuer_id_hex.toLowerCase())
          ) {
            return errorResponse("Thank-You password does not match this rescue mission's identity, dungeon, floor, or rescuer");
          }

          if (rescue.thank_you_password) {
            if (rescue.thank_you_password === cleanTy) {
              return jsonResponse({
                success: true,
                already_recorded: true,
                id: rescueId,
                status: "completed",
                thank_you_recorded: true,
                message: "Thank-You Mail already delivered.",
              });
            }
            return errorResponse("Thank-You mail has already been submitted for this rescue", 409);
          }

          const res = await env.DB.prepare(
            `UPDATE rescues
             SET thank_you_password = ?, updated_at = ?
             WHERE id = ? AND status = 'completed' AND thank_you_password IS NULL`
          )
            .bind(cleanTy, now, rescueId)
            .run();

          if (res.meta.changes === 0) {
            return errorResponse("Thank-You mail has already been recorded or rescue is not completed", 409);
          }

          return jsonResponse({
            success: true,
            id: rescueId,
            status: "completed",
            thank_you_recorded: true,
            message: "Thank-You Mail delivered to your rescuer!",
          });
        }
      }

      return errorResponse("Endpoint not found", 404);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      return errorResponse(`Internal server error: ${msg}`, 500);
    }
  },
};
