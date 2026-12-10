#!/usr/bin/env python3
"""
Integration & parity tests for the Cloudflare Rescue Worker (services/rescue-worker/src/index.ts)
and the Python Wonder Mail / Rescue codec (tools/wondermail.py).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tools.wondermail import (
    RescueMailData,
    create_aok_from_sos,
    create_thank_you_from_aok,
    encode_rescue_mail,
    mail_id_to_hex,
)

WORKER_SRC = REPO_ROOT / "services" / "rescue-worker" / "src" / "index.ts"
MIGRATE_SCRIPT = REPO_ROOT / "services" / "rescue-worker" / "scripts" / "apply_migrations.mjs"

MOCK_D1_JS = r"""
class MockPreparedStatement {
  constructor(db, sql) {
    this.db = db;
    this.sql = sql.replace(/\s+/g, " ").trim();
    this.args = [];
  }
  bind(...args) {
    this.args = args;
    return this;
  }
  async first() {
    return this.db._first(this.sql, this.args);
  }
  async all() {
    return { results: this.db._all(this.sql, this.args) };
  }
  async run() {
    return { meta: { changes: this.db._run(this.sql, this.args) } };
  }
}

class MockD1Database {
  constructor() {
    this.rows = [];
  }
  prepare(sql) {
    return new MockPreparedStatement(this, sql);
  }
  _filterList(sql, args) {
    let idx = 0;
    const status = args[idx++];
    let filtered = this.rows.filter((r) => r.status === status);
    if (sql.includes("AND dungeon_id = ?")) {
      const did = args[idx++];
      filtered = filtered.filter((r) => r.dungeon_id === did);
    }
    if (sql.includes("AND id != ?")) {
      const excludeId = args[idx++];
      filtered = filtered.filter((r) => r.id !== excludeId);
    }
    return { filtered, nextIdx: idx };
  }
  _first(sql, args) {
    if (sql.startsWith("SELECT COUNT(*) AS total FROM rescues WHERE status = ?")) {
      const { filtered } = this._filterList(sql, args);
      return { total: filtered.length };
    }
    if (sql.startsWith("UPDATE rescues SET status = 'claimed'")) {
      const changes = this._run(sql, args);
      if (changes === 0) return null;
      const id = args[4];
      const hit = this.rows.find((r) => r.id === id);
      return hit ? { ...hit } : null;
    }
    if (sql.includes("WHERE status IN ('open', 'claimed')")) {
      const [sosPwd, did, floor, mailIdHex] = args;
      const hit = this.rows.find(
        (r) =>
          (r.status === "open" || r.status === "claimed") &&
          (r.sos_password === sosPwd ||
            (r.dungeon_id === did && r.floor === floor && r.mail_id_hex === mailIdHex))
      );
      return hit ? { ...hit } : null;
    }
    if (sql.includes("FROM rescues WHERE id = ?")) {
      const [id] = args;
      const hit = this.rows.find((r) => r.id === id);
      return hit ? { ...hit } : null;
    }
    throw new Error("Unsupported _first SQL: " + sql);
  }
  _all(sql, args) {
    if (sql.startsWith("SELECT * FROM rescues WHERE status = ?")) {
      const { filtered, nextIdx } = this._filterList(sql, args);
      const limit = args[nextIdx];
      const offset = args[nextIdx + 1];
      const sorted = [...filtered].sort((a, b) => b.created_at - a.created_at);
      return sorted.slice(offset, offset + limit).map((r) => ({ ...r }));
    }
    throw new Error("Unsupported _all SQL: " + sql);
  }
  _run(sql, args) {
    if (sql.startsWith("INSERT INTO rescues")) {
      const [
        id,
        rescue_id,
        mail_id_hex,
        revives_left,
        dungeon_id,
        floor,
        team_name,
        client_species,
        sos_password,
        friend_code,
        owner_token,
        created_at,
        updated_at,
      ] = args;
      const conflict = this.rows.find(
        (r) =>
          (r.status === "open" || r.status === "claimed") &&
          ((r.dungeon_id === dungeon_id &&
            r.floor === floor &&
            r.mail_id_hex &&
            r.mail_id_hex === mail_id_hex) ||
            r.sos_password === sos_password)
      );
      if (conflict) {
        throw new Error("UNIQUE constraint failed: rescues.mail_id_hex");
      }
      this.rows.push({
        id,
        rescue_id,
        mail_id_hex,
        rescuer_id_hex: null,
        revives_left,
        dungeon_id,
        floor,
        team_name,
        client_species,
        sos_password,
        aok_password: null,
        thank_you_password: null,
        status: "open",
        rescuer_team_name: null,
        friend_code,
        owner_token,
        claim_token: null,
        claim_expires_at: null,
        created_at,
        updated_at,
      });
      return 1;
    }
    if (sql.startsWith("UPDATE rescues SET status = 'open', claim_expires_at = NULL, rescuer_team_name = NULL, claim_token = NULL")) {
      const [updatedAt, now] = args;
      let changes = 0;
      for (const r of this.rows) {
        if (r.status === "claimed" && r.claim_expires_at !== null && r.claim_expires_at < now) {
          r.status = "open";
          r.claim_expires_at = null;
          r.rescuer_team_name = null;
          r.claim_token = null;
          r.updated_at = updatedAt;
          changes++;
        }
      }
      return changes;
    }
    if (sql.startsWith("UPDATE rescues SET status = 'open', claim_token = NULL")) {
      const [updatedAt, id, claimToken] = args;
      const r = this.rows.find(
        (row) => row.id === id && row.status === "claimed" && row.claim_token === claimToken
      );
      if (!r) return 0;
      r.status = "open";
      r.claim_token = null;
      r.claim_expires_at = null;
      r.rescuer_team_name = null;
      r.updated_at = updatedAt;
      return 1;
    }
    if (sql.startsWith("UPDATE rescues SET status = 'expired', claim_expires_at = NULL, claim_token = NULL, rescuer_team_name = NULL")) {
      const [updatedAt, cutoff] = args;
      let changes = 0;
      for (const r of this.rows) {
        if (r.status === "open" && r.created_at < cutoff) {
          r.status = "expired";
          r.claim_expires_at = null;
          r.claim_token = null;
          r.rescuer_team_name = null;
          r.updated_at = updatedAt;
          changes++;
        }
      }
      return changes;
    }
    if (sql.startsWith("UPDATE rescues SET status = 'claimed'")) {
      const [rescuerTeam, claimToken, claimExpires, updatedAt, id, now] = args;
      const r = this.rows.find(
        (row) =>
          row.id === id &&
          (row.status === "open" || (row.status === "claimed" && row.claim_expires_at !== null && row.claim_expires_at < now))
      );
      if (!r) return 0;
      r.status = "claimed";
      r.rescuer_team_name = rescuerTeam;
      r.claim_token = claimToken;
      r.claim_expires_at = claimExpires;
      r.updated_at = updatedAt;
      return 1;
    }
    if (sql.startsWith("UPDATE rescues SET status = 'expired', claim_token = NULL, claim_expires_at = NULL")) {
      const [updatedAt, id, ownerToken] = args;
      const r = this.rows.find(
        (row) =>
          row.id === id &&
          (row.status === "open" || row.status === "claimed") &&
          row.owner_token === ownerToken
      );
      if (!r) return 0;
      r.status = "expired";
      r.claim_token = null;
      r.claim_expires_at = null;
      r.updated_at = updatedAt;
      return 1;
    }
    if (sql.startsWith("UPDATE rescues SET status = 'completed'")) {
      const [aokPwd, rescuerIdHex, updatedAt, id, now, allowLegacyNullClaim, claimToken] = args;
      const r = this.rows.find(
        (row) =>
          row.id === id &&
          (row.status === "open" ||
            (row.status === "claimed" && row.claim_expires_at !== null && row.claim_expires_at < now) ||
            (row.status === "claimed" &&
              ((row.claim_token === null && allowLegacyNullClaim === 1) ||
                (claimToken !== null && claimToken !== undefined && row.claim_token === claimToken))))
      );
      if (!r) return 0;
      r.status = "completed";
      r.aok_password = aokPwd;
      r.rescuer_id_hex = rescuerIdHex;
      r.updated_at = updatedAt;
      return 1;
    }
    if (sql.startsWith("UPDATE rescues SET thank_you_password = ?")) {
      const [tyPwd, updatedAt, id] = args;
      const r = this.rows.find(
        (row) => row.id === id && row.status === "completed" && row.thank_you_password === null
      );
      if (!r) return 0;
      r.thank_you_password = tyPwd;
      r.updated_at = updatedAt;
      return 1;
    }
    throw new Error("Unsupported _run SQL: " + sql);
  }
}
"""


def _node_ts_args() -> list[str] | None:
    node = shutil.which("node")
    if not node:
        return None
    res = subprocess.run([node, "--version"], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return None
    ver = res.stdout.strip().lstrip("v").split(".")
    try:
        major, minor = int(ver[0]), int(ver[1])
    except (ValueError, IndexError):
        return None
    if (major, minor) < (22, 6):
        return None
    if (major, minor) < (23, 6):
        return ["--experimental-strip-types"]
    return []


def _run_node_script(script_body: str) -> dict:
    node = shutil.which("node")
    ts_args = _node_ts_args()
    assert node is not None and ts_args is not None
    with tempfile.TemporaryDirectory() as td:
        script_path = Path(td) / "driver.mjs"
        script_path.write_text(script_body, encoding="utf-8")
        res = subprocess.run(
            [node, *ts_args, str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise AssertionError(
                f"Node worker harness failed ({res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        return json.loads(res.stdout)


@unittest.skipUnless(_node_ts_args() is not None, "Node.js >= 22.6 required to execute rescue-worker TypeScript tests")
class TestRescueWorker(unittest.TestCase):
    def test_parse_rescue_mail_parity_with_64bit_eos_ids(self) -> None:
        cases = []
        ids = (
            0x0000000000000000,
            0x0000000080000000,
            0x012345679ABCDEF0,
            0xFFFFFFFFFFFFFFFF,
        )
        kinds = ("SOS", "A-OK", "THANK-YOU", "A-OK")
        for idx, (rid, kind) in enumerate(zip(ids, kinds)):
            mail = RescueMailData(
                kind=kind,
                dungeon_id=24 + idx,
                floor=10 + idx,
                team_name=f"Team{idx}",
                rescue_id=rid,
                revives_left=3 - (idx % 3),
                dungeon_seed=0x13579B if kind == "SOS" else 0,
                rescuer_id=0x1122334455667788 if kind != "SOS" else 0xF0E1D2C3B4A59687,
                reward_item=0x456 if kind != "SOS" else 0,
                reward_param=0x402 if kind != "SOS" else 0,
            )
            kind_num = {"SOS": 1, "A-OK": 4, "THANK-YOU": 5}[kind]
            cases.append((kind_num, mail, encode_rescue_mail(mail)))

        passwords = [pwd for _, _, pwd in cases]
        out = _run_node_script(f"""
import {{ pathToFileURL }} from "node:url";
const mod = await import(pathToFileURL({json.dumps(str(WORKER_SRC))}).href);
const results = {json.dumps(passwords)}.map((pwd) => mod.parseRescueMail(pwd));
process.stdout.write(JSON.stringify({{ results }}));
""")
        for (kind_num, mail, _pwd), parsed in zip(cases, out["results"]):
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["mailType"], kind_num)
            self.assertEqual(parsed["dungeonId"], mail.dungeon_id)
            self.assertEqual(parsed["floor"], mail.floor)
            self.assertEqual(parsed["mailIdHex"], mail_id_to_hex(mail.rescue_id))
            self.assertEqual(parsed["rescueIdLo32"], mail.rescue_id & 0xFFFFFFFF)
            self.assertEqual(parsed["revivesLeft"], mail.revives_left)
            self.assertEqual(parsed["teamName"], mail.team_name)
            self.assertEqual(parsed["rescuerIdHex"], mail_id_to_hex(mail.rescuer_id))
            self.assertEqual(parsed["rewardItem"], mail.reward_item)
            self.assertEqual(parsed["rewardParam"], mail.reward_param)

    def test_stateful_lifecycle_identity_auth_unclaim_cancel_and_expiry(self) -> None:
        sos = RescueMailData("SOS", 24, 15, "Pokepals", rescue_id=0xCAFE00019ABCDEF0, revives_left=3, dungeon_seed=0xABCDEF)
        sos_pwd = encode_rescue_mail(sos)
        aok = create_aok_from_sos(sos, rescuer_team="Saviors", rescuer_id=0x1111222233334444, reward_item=105, reward_param=1)
        aok_pwd = encode_rescue_mail(aok)
        other_aok_pwd = encode_rescue_mail(
            create_aok_from_sos(sos, rescuer_team="Other", rescuer_id=0x9999888877776666)
        )
        unrelated_aok_pwd = encode_rescue_mail(
            RescueMailData("A-OK", 24, 15, "Saviors", rescue_id=0xCAFE00029ABCDEF0, revives_left=2, rescuer_id=0x1111222233334444)
        )
        ty_pwd = encode_rescue_mail(create_thank_you_from_aok(aok, team_name="Pokepals"))
        wrong_ty_id_pwd = encode_rescue_mail(
            RescueMailData("THANK-YOU", 24, 15, "Pokepals", rescue_id=0xCAFE00029ABCDEF0, revives_left=2, rescuer_id=0x1111222233334444)
        )
        wrong_ty_rescuer_pwd = encode_rescue_mail(
            RescueMailData("THANK-YOU", 24, 15, "Pokepals", rescue_id=0xCAFE00019ABCDEF0, revives_left=2, rescuer_id=0x5555555555555555)
        )

        # Second SOS created strictly with sos_password only, to exercise unclaim + owner cancel + open expiry
        sos2 = RescueMailData("SOS", 14, 9, "SoloSOS", rescue_id=0xDEADBEEFCAFE0002, revives_left=2, dungeon_seed=0x112233)
        sos2_pwd = encode_rescue_mail(sos2)

        out = _run_node_script(f"""
import {{ pathToFileURL }} from "node:url";
const mod = await import(pathToFileURL({json.dumps(str(WORKER_SRC))}).href);
const worker = mod.default;
{MOCK_D1_JS}
const db = new MockD1Database();
const env = {{ DB: db, MAX_CLAIM_DURATION_HOURS: "24", MAX_OPEN_DURATION_HOURS: "168" }};
async function call(method, path, body) {{
  const init = {{ method, headers: {{}} }};
  if (body !== undefined) {{
    init.headers["Content-Type"] = "application/json";
    init.body = typeof body === "string" ? body : JSON.stringify(body);
  }}
  const r = await worker.fetch(new Request("https://rescue.example" + path, init), env);
  return {{ status: r.status, json: await r.json() }};
}}

const out = {{}};
out.health = await call("GET", "/health");
out.oversize = await call("POST", "/v1/rescues", JSON.stringify({{ sos_password: "x".repeat(9000) }}));

out.create = await call("POST", "/v1/rescues", {{
  sos_password: {json.dumps(sos_pwd)}, friend_code: "1234-5678-9012"
}});
out.dupCreate = await call("POST", "/v1/rescues", {{
  sos_password: {json.dumps(sos_pwd)}
}});
const id = out.create.json.id;
const ownerToken = out.create.json.owner_token;

out.listOpen = await call("GET", "/v1/rescues?status=open");
out.getSingle = await call("GET", "/v1/rescues/" + id);
out.claim1 = await call("POST", "/v1/rescues/" + id + "/claim", {{ rescuer_team_name: "Saviors" }});
const claimToken1 = out.claim1.json.claim_token;
out.claim2 = await call("POST", "/v1/rescues/" + id + "/claim", {{ rescuer_team_name: "Rivals" }});

// Unclaim with wrong token rejected; valid unclaim reverts to open
out.unclaimWrong = await call("POST", "/v1/rescues/" + id + "/unclaim", {{ claim_token: "wrong" }});
out.unclaimOk = await call("POST", "/v1/rescues/" + id + "/unclaim", {{ claim_token: claimToken1 }});
out.reclaimAfterUnclaim = await call("POST", "/v1/rescues/" + id + "/claim", {{ rescuer_team_name: "Helpers" }});

// Expire claim, list open rescues (reverts), then re-claim by Rivals
db.rows[0].claim_expires_at = Math.floor(Date.now() / 1000) - 10;
out.listAfterExpire = await call("GET", "/v1/rescues?status=open");
out.claimReclaimed = await call("POST", "/v1/rescues/" + id + "/claim", {{ rescuer_team_name: "Rivals" }});
const claimToken2 = out.claimReclaimed.json.claim_token;

out.completeWrongToken = await call("POST", "/v1/rescues/" + id + "/complete", {{
  aok_password: {json.dumps(aok_pwd)}, claim_token: claimToken1
}});
out.completeWrongId = await call("POST", "/v1/rescues/" + id + "/complete", {{
  aok_password: {json.dumps(unrelated_aok_pwd)}, claim_token: claimToken2
}});
out.thankYouEarly = await call("POST", "/v1/rescues/" + id + "/thank-you", {{
  thank_you_password: {json.dumps(ty_pwd)}, owner_token: ownerToken
}});
out.completeOk = await call("POST", "/v1/rescues/" + id + "/complete", {{
  aok_password: {json.dumps(aok_pwd)}, claim_token: claimToken2
}});
out.completeIdempotent = await call("POST", "/v1/rescues/" + id + "/complete", {{
  aok_password: {json.dumps(aok_pwd)}, claim_token: claimToken2
}});
out.completeConflictDifferentAok = await call("POST", "/v1/rescues/" + id + "/complete", {{
  aok_password: {json.dumps(other_aok_pwd)}, claim_token: claimToken2
}});
out.tyWrongOwner = await call("POST", "/v1/rescues/" + id + "/thank-you", {{
  thank_you_password: {json.dumps(ty_pwd)}, owner_token: "wrong-token"
}});
out.tyWrongId = await call("POST", "/v1/rescues/" + id + "/thank-you", {{
  thank_you_password: {json.dumps(wrong_ty_id_pwd)}, owner_token: ownerToken
}});
out.tyWrongRescuer = await call("POST", "/v1/rescues/" + id + "/thank-you", {{
  thank_you_password: {json.dumps(wrong_ty_rescuer_pwd)}, owner_token: ownerToken
}});
out.tyOk = await call("POST", "/v1/rescues/" + id + "/thank-you", {{
  thank_you_password: {json.dumps(ty_pwd)}, owner_token: ownerToken
}});
out.tyIdempotent = await call("POST", "/v1/rescues/" + id + "/thank-you", {{
  thank_you_password: {json.dumps(ty_pwd)}, owner_token: ownerToken
}});
out.cancelCompleted = await call("POST", "/v1/rescues/" + id + "/cancel", {{ owner_token: ownerToken }});
out.finalGet = await call("GET", "/v1/rescues/" + id);

// Second rescue: cancel + stale open expiry test
const c2 = await call("POST", "/v1/rescues", {{ sos_password: {json.dumps(sos2_pwd)} }});
const id2 = c2.json.id;
const owner2 = c2.json.owner_token;
out.cancelWrongOwner = await call("POST", "/v1/rescues/" + id2 + "/cancel", {{ owner_token: "wrong" }});
out.cancelOk = await call("POST", "/v1/rescues/" + id2 + "/cancel", {{ owner_token: owner2 }});

const c3 = await call("POST", "/v1/rescues", {{ sos_password: {json.dumps(sos2_pwd)} }});
const row3 = db.rows.find((r) => r.id === c3.json.id);
row3.created_at = Math.floor(Date.now() / 1000) - 200 * 3600;
out.listAfterOpenExpiry = await call("GET", "/v1/rescues?status=open");
out.getExpiredRow3 = await call("GET", "/v1/rescues/" + c3.json.id);

out.badStatus = await call("GET", "/v1/rescues?status=bogus");
out.badDungeon = await call("GET", "/v1/rescues?dungeon_id=abc");
out.badJson = await call("POST", "/v1/rescues", "{{not json");
process.stdout.write(JSON.stringify(out));
""")

        self.assertEqual(out["health"]["status"], 200)
        self.assertEqual(out["oversize"]["status"], 413)
        self.assertEqual(out["create"]["status"], 201)
        self.assertEqual(out["create"]["json"]["mail_id_hex"], "cafe00019abcdef0")
        self.assertEqual(out["create"]["json"]["rescue_id"], 0x9ABCDEF0)
        self.assertEqual(out["dupCreate"]["status"], 409)

        list_row = out["listOpen"]["json"]["rescues"][0]
        self.assertNotIn("friend_code", list_row)
        self.assertNotIn("owner_token", list_row)
        self.assertNotIn("claim_token", list_row)

        single_row = out["getSingle"]["json"]["rescue"]
        self.assertNotIn("friend_code", single_row)
        self.assertNotIn("owner_token", single_row)
        self.assertNotIn("claim_token", single_row)

        self.assertEqual(out["claim1"]["status"], 200)
        self.assertEqual(out["claim1"]["json"]["sos_password"], sos_pwd)
        self.assertEqual(out["claim1"]["json"]["mail_id_hex"], "cafe00019abcdef0")
        self.assertEqual(out["claim2"]["status"], 409)
        self.assertEqual(out["unclaimWrong"]["status"], 403)
        self.assertEqual(out["unclaimOk"]["status"], 200)
        self.assertEqual(out["reclaimAfterUnclaim"]["status"], 200)
        self.assertEqual(out["listAfterExpire"]["status"], 200)
        self.assertEqual(out["listAfterExpire"]["json"]["count"], 1)
        self.assertEqual(out["claimReclaimed"]["status"], 200)
        self.assertEqual(out["completeWrongToken"]["status"], 403)
        self.assertEqual(out["completeWrongId"]["status"], 400)
        self.assertEqual(out["thankYouEarly"]["status"], 409)
        self.assertEqual(out["completeOk"]["status"], 200)
        self.assertEqual(out["completeOk"]["json"]["rescuer_id_hex"], "1111222233334444")
        self.assertEqual(out["completeIdempotent"]["status"], 200)
        self.assertTrue(out["completeIdempotent"]["json"]["already_completed"])
        self.assertEqual(out["completeConflictDifferentAok"]["status"], 409)
        self.assertEqual(out["tyWrongOwner"]["status"], 403)
        self.assertEqual(out["tyWrongId"]["status"], 400)
        self.assertEqual(out["tyWrongRescuer"]["status"], 400)
        self.assertEqual(out["tyOk"]["status"], 200)
        self.assertTrue(out["tyOk"]["json"]["thank_you_recorded"])
        self.assertEqual(out["tyIdempotent"]["status"], 200)
        self.assertTrue(out["tyIdempotent"]["json"]["already_recorded"])
        self.assertEqual(out["cancelCompleted"]["status"], 409)
        self.assertEqual(out["cancelWrongOwner"]["status"], 403)
        self.assertEqual(out["cancelOk"]["status"], 200)
        self.assertEqual(out["cancelOk"]["json"]["status"], "expired")
        self.assertEqual(out["listAfterOpenExpiry"]["json"]["count"], 0)
        self.assertEqual(out["getExpiredRow3"]["json"]["rescue"]["status"], "expired")

        final_rescue = out["finalGet"]["json"]["rescue"]
        self.assertEqual(final_rescue["status"], "completed")
        self.assertEqual(final_rescue["aok_password"], aok_pwd)
        self.assertEqual(final_rescue["thank_you_password"], ty_pwd)
        self.assertEqual(final_rescue["rescuer_id_hex"], "1111222233334444")
        self.assertNotIn("friend_code", final_rescue)
        self.assertNotIn("owner_token", final_rescue)
        self.assertNotIn("claim_token", final_rescue)
        self.assertEqual(out["badStatus"]["status"], 400)
        self.assertEqual(out["badDungeon"]["status"], 400)
        self.assertEqual(out["badJson"]["status"], 400)

    def test_legacy_unexpired_claim_with_null_token_can_complete(self) -> None:
        sos = RescueMailData("SOS", 12, 8, "Legacy", rescue_id=0x0000000000000000, revives_left=3)
        sos_pwd = encode_rescue_mail(sos)
        aok_pwd = encode_rescue_mail(create_aok_from_sos(sos, rescuer_team="Helper"))

        out = _run_node_script(f"""
import {{ pathToFileURL }} from "node:url";
const mod = await import(pathToFileURL({json.dumps(str(WORKER_SRC))}).href);
const worker = mod.default;
{MOCK_D1_JS}
const db = new MockD1Database();
const now = Math.floor(Date.now() / 1000);
db.rows.push({{
  id: "11111111-1111-1111-1111-111111111111",
  rescue_id: 0,
  mail_id_hex: "0000000000000000",
  rescuer_id_hex: null,
  revives_left: 3,
  dungeon_id: 12,
  floor: 8,
  team_name: "Legacy",
  client_species: 0,
  sos_password: {json.dumps(sos_pwd)},
  aok_password: null,
  thank_you_password: null,
  status: "claimed",
  rescuer_team_name: "Helper",
  friend_code: null,
  owner_token: null,
  claim_token: null,
  claim_expires_at: now + 3600,
  created_at: now - 100,
  updated_at: now - 100,
}});
const env = {{ DB: db, MAX_CLAIM_DURATION_HOURS: "24" }};
const r = await worker.fetch(
  new Request("https://rescue.example/v1/rescues/11111111-1111-1111-1111-111111111111/complete", {{
    method: "POST",
    headers: {{ "Content-Type": "application/json" }},
    body: JSON.stringify({{ aok_password: {json.dumps(aok_pwd)} }}),
  }}),
  env
);
process.stdout.write(JSON.stringify({{ status: r.status, json: await r.json() }}));
""")
        self.assertEqual(out["status"], 200)
        self.assertEqual(out["json"]["status"], "completed")
        self.assertEqual(out["json"]["rescue_id"], 0)

    def test_claim_token_type_validation_and_null_owner_token_rejection(self) -> None:
        sos = RescueMailData("SOS", 12, 8, "Legacy", rescue_id=0x12345678, revives_left=3)
        sos_pwd = encode_rescue_mail(sos)
        aok = create_aok_from_sos(sos, rescuer_team="Helper")
        aok_pwd = encode_rescue_mail(aok)
        ty_pwd = encode_rescue_mail(create_thank_you_from_aok(aok, team_name="Legacy"))

        out = _run_node_script(f"""
import {{ pathToFileURL }} from "node:url";
const mod = await import(pathToFileURL({json.dumps(str(WORKER_SRC))}).href);
const worker = mod.default;
{MOCK_D1_JS}
const db = new MockD1Database();
const now = Math.floor(Date.now() / 1000);
db.rows.push({{
  id: "22222222-2222-2222-2222-222222222222",
  rescue_id: 0x12345678,
  mail_id_hex: "0000000012345678",
  rescuer_id_hex: "cafebabecafed00d",
  revives_left: 3,
  dungeon_id: 12,
  floor: 8,
  team_name: "Legacy",
  client_species: 0,
  sos_password: {json.dumps(sos_pwd)},
  aok_password: {json.dumps(aok_pwd)},
  thank_you_password: null,
  status: "completed",
  rescuer_team_name: "Helper",
  friend_code: null,
  owner_token: null,
  claim_token: null,
  claim_expires_at: null,
  created_at: now - 100,
  updated_at: now - 50,
}});
const env = {{ DB: db, MAX_CLAIM_DURATION_HOURS: "24" }};
const badClaimToken = await worker.fetch(
  new Request("https://rescue.example/v1/rescues/22222222-2222-2222-2222-222222222222/complete", {{
    method: "POST",
    headers: {{ "Content-Type": "application/json" }},
    body: JSON.stringify({{ aok_password: {json.dumps(aok_pwd)}, claim_token: 12345 }}),
  }}),
  env
);
const nullOwnerThankYou = await worker.fetch(
  new Request("https://rescue.example/v1/rescues/22222222-2222-2222-2222-222222222222/thank-you", {{
    method: "POST",
    headers: {{ "Content-Type": "application/json" }},
    body: JSON.stringify({{ thank_you_password: {json.dumps(ty_pwd)} }}),
  }}),
  env
);
process.stdout.write(JSON.stringify({{
  badClaimStatus: badClaimToken.status,
  nullOwnerStatus: nullOwnerThankYou.status,
}}));
""")
        self.assertEqual(out["badClaimStatus"], 400)
        self.assertEqual(out["nullOwnerStatus"], 403)

    def test_sqlite_migration_backfill_and_actual_completion_sql(self) -> None:
        sos_a = RescueMailData("SOS", 10, 4, "TeamA", rescue_id=0x0001000011111111, revives_left=3)
        sos_b = RescueMailData("SOS", 10, 4, "TeamB", rescue_id=0x0002000022222222, revives_left=2)
        sos_zero = RescueMailData("SOS", 11, 5, "TeamZ", rescue_id=0, revives_left=3)
        pwd_a = encode_rescue_mail(sos_a)
        pwd_b = encode_rescue_mail(sos_b)
        pwd_zero = encode_rescue_mail(sos_zero)
        aok_a = encode_rescue_mail(create_aok_from_sos(sos_a, rescuer_team="Rescuer", rescuer_id=0xAAAAAAAA11111111))
        aok_b = encode_rescue_mail(create_aok_from_sos(sos_b, rescuer_team="Rescuer", rescuer_id=0xBBBBBBBB22222222))

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test_d1.sqlite"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE rescues (
                    id TEXT PRIMARY KEY,
                    rescue_id INTEGER NOT NULL DEFAULT 0,
                    dungeon_id INTEGER NOT NULL,
                    floor INTEGER NOT NULL,
                    team_name TEXT NOT NULL,
                    client_species INTEGER NOT NULL,
                    sos_password TEXT NOT NULL,
                    aok_password TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    rescuer_team_name TEXT,
                    friend_code TEXT,
                    claim_expires_at INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX idx_rescues_active_rescue_id ON rescues(rescue_id);
                """
            )
            conn.execute(
                "INSERT INTO rescues (id, rescue_id, dungeon_id, floor, team_name, client_species, sos_password, status, claim_expires_at, created_at, updated_at) VALUES (?, 0, ?, ?, ?, ?, ?, 'claimed', 9999999999, 100, 100)",
                ("row-a", 10, 4, "TeamA", 0, pwd_a),
            )
            conn.execute(
                "INSERT INTO rescues (id, rescue_id, dungeon_id, floor, team_name, client_species, sos_password, status, created_at, updated_at) VALUES (?, 0, ?, ?, ?, ?, ?, 'open', 101, 101)",
                ("row-b", 10, 4, "TeamB", 0, pwd_b),
            )
            conn.execute(
                "INSERT INTO rescues (id, rescue_id, dungeon_id, floor, team_name, client_species, sos_password, status, created_at, updated_at) VALUES (?, 0, ?, ?, ?, ?, ?, 'open', 102, 102)",
                ("row-zero", 11, 5, "TeamZ", 0, pwd_zero),
            )
            conn.commit()
            conn.close()

            sqlite_bridge_py = (
                "import json, sqlite3, sys; "
                "c = sqlite3.connect(sys.argv[1]); "
                "c.row_factory = sqlite3.Row; "
                "sql = sys.argv[2]; "
                "st = [s.strip() for s in sql.split(';') if s.strip()]; "
                "cur = c.cursor(); "
                "rows = []; "
                "[rows.extend([dict(r) for r in cur.execute(s).fetchall()]) if s.upper().startswith('SELECT') or s.upper().startswith('PRAGMA') else cur.execute(s) for s in st]; "
                "c.commit(); c.close(); "
                "print(json.dumps([{'results': rows}]))"
            )

            out = _run_node_script(f"""
import {{ execFileSync }} from "node:child_process";
import {{ pathToFileURL }} from "node:url";
const mig = await import(pathToFileURL({json.dumps(str(MIGRATE_SCRIPT))}).href);
const workerMod = await import(pathToFileURL({json.dumps(str(WORKER_SRC))}).href);
const execSql = (sql) => {{
  const res = execFileSync({json.dumps(sys.executable)}, ["-c", {json.dumps(sqlite_bridge_py)}, {json.dumps(str(db_path))}, sql], {{ encoding: "utf8" }});
  return JSON.parse(res);
}};
const result = mig.migrateDatabase(execSql, {{ batchSize: 1 }});

{MOCK_D1_JS}
const mockDb = new MockD1Database();
const now = Math.floor(Date.now() / 1000);
mockDb.rows.push({{
  id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
  rescue_id: 0x11111111,
  mail_id_hex: "0001000011111111",
  rescuer_id_hex: null,
  revives_left: 3,
  dungeon_id: 10,
  floor: 4,
  team_name: "TeamA",
  client_species: 0,
  sos_password: {json.dumps(pwd_a)},
  aok_password: null,
  thank_you_password: null,
  status: "claimed",
  rescuer_team_name: "Rescuer",
  friend_code: null,
  owner_token: null,
  claim_token: null,
  claim_expires_at: now + 3600,
  created_at: now - 100,
  updated_at: now - 100,
}});
let capturedCompletionSql = null;
const origPrepare = mockDb.prepare.bind(mockDb);
mockDb.prepare = (sql) => {{
  if (sql.includes("SET status = 'completed'")) {{
    capturedCompletionSql = sql;
  }}
  return origPrepare(sql);
}};
await workerMod.default.fetch(
  new Request("https://rescue.example/v1/rescues/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/complete", {{
    method: "POST",
    headers: {{ "Content-Type": "application/json" }},
    body: JSON.stringify({{ aok_password: {json.dumps(aok_a)} }}),
  }}),
  {{ DB: mockDb, MAX_CLAIM_DURATION_HOURS: "24" }}
);

process.stdout.write(JSON.stringify({{ ...result, capturedCompletionSql }}));
""")
            self.assertEqual(out["backfilled"], 3)
            completion_sql = out["capturedCompletionSql"]
            self.assertIsNotNone(completion_sql)

            conn = sqlite3.connect(db_path)
            rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, rescue_id, mail_id_hex FROM rescues").fetchall()}
            self.assertEqual(rows["row-a"], (0x11111111, "0001000011111111"))
            self.assertEqual(rows["row-b"], (0x22222222, "0002000022222222"))
            self.assertEqual(rows["row-zero"], (0, "0000000000000000"))

            cur = conn.execute(completion_sql, (aok_a, "aaaaaaaa11111111", 200, "row-a", 200, 1, None))
            self.assertEqual(cur.rowcount, 1)

            conn.execute(
                "UPDATE rescues SET status = 'claimed', claim_token = 'tok-1', claim_expires_at = 9999999999 WHERE id = 'row-b'"
            )
            cur = conn.execute(completion_sql, (aok_b, "bbbbbbbb22222222", 200, "row-b", 200, 0, "wrong-tok"))
            self.assertEqual(cur.rowcount, 0)
            cur = conn.execute(completion_sql, (aok_b, "bbbbbbbb22222222", 200, "row-b", 200, 0, "tok-1"))
            self.assertEqual(cur.rowcount, 1)
            conn.close()

    def test_list_pagination_and_exclude_id(self) -> None:
        mails = []
        for idx in range(20):
            sos = RescueMailData(
                kind="SOS",
                dungeon_id=10 + (idx % 3),
                floor=2 + idx,
                team_name=f"Team{idx:02d}",
                rescue_id=0x5000000000000000 + idx,
                dungeon_seed=0x2000 + idx,
            )
            mails.append(encode_rescue_mail(sos))

        result = _run_node_script(
            f"""
import worker from {json.dumps(WORKER_SRC.as_uri())};
{MOCK_D1_JS}

const db = new MockD1Database();
const env = {{ DB: db, MAX_CLAIM_DURATION_HOURS: "24", MAX_OPEN_DURATION_HOURS: "168" }};
const passwords = {json.dumps(mails)};
const createdIds = [];
const baseCreated = Math.floor(Date.now() / 1000) - 500;
for (let i = 0; i < passwords.length; i++) {{
  const res = await worker.fetch(
    new Request("https://rescue.example/v1/rescues", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ sos_password: passwords[i] }}),
    }}),
    env
  );
  const data = await res.json();
  createdIds.push(data.id);
  db.rows[db.rows.length - 1].created_at = baseCreated + i;
}}

const p1 = await (await worker.fetch(
  new Request("https://rescue.example/v1/rescues?status=open&limit=8&offset=0"), env
)).json();
const p2 = await (await worker.fetch(
  new Request("https://rescue.example/v1/rescues?status=open&limit=8&offset=8"), env
)).json();
const p3 = await (await worker.fetch(
  new Request("https://rescue.example/v1/rescues?status=open&limit=8&offset=16"), env
)).json();
const excl = await (await worker.fetch(
  new Request(`https://rescue.example/v1/rescues?status=open&limit=8&offset=0&exclude_id=${{createdIds[19]}}`), env
)).json();
const badExcl = await worker.fetch(
  new Request("https://rescue.example/v1/rescues?status=open&exclude_id=bad!id"), env
);

console.log(JSON.stringify({{
  p1: {{ count: p1.count, total: p1.total, limit: p1.limit, offset: p1.offset, has_more: p1.has_more }},
  p2: {{ count: p2.count, total: p2.total, limit: p2.limit, offset: p2.offset, has_more: p2.has_more }},
  p3: {{ count: p3.count, total: p3.total, limit: p3.limit, offset: p3.offset, has_more: p3.has_more }},
  exclTotal: excl.total,
  exclHasExcluded: excl.rescues.some((r) => r.id === createdIds[19]),
  badExclStatus: badExcl.status,
}}));
"""
        )
        self.assertEqual(result["p1"], {"count": 8, "total": 20, "limit": 8, "offset": 0, "has_more": True})
        self.assertEqual(result["p2"], {"count": 8, "total": 20, "limit": 8, "offset": 8, "has_more": True})
        self.assertEqual(result["p3"], {"count": 4, "total": 20, "limit": 8, "offset": 16, "has_more": False})
        self.assertEqual(result["exclTotal"], 19)
        self.assertFalse(result["exclHasExcluded"])
        self.assertEqual(result["badExclStatus"], 400)


if __name__ == "__main__":
    unittest.main()
