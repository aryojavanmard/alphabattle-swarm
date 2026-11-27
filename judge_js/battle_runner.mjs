#!/usr/bin/env node
/**
 * Sealed Pokémon Showdown BattleStream match runner for AlphaBattle Research Swarm.
 *
 * - Runs battles directly inside smogon/pokemon-showdown's in-process BattleStream
 *   (NO WebSocket server for agent code to connect to or tamper with).
 * - Uses BattleStreams.getPlayerStreams() so `|split|p1` private HP/details are cleanly
 *   separated per player with zero information leakage.
 * - Spawns TWO persistent battle-ID-multiplexed stdio players (candidate + champion) ONCE,
 *   then streams fresh-seed mirrored game pairs (swapped p1/p2) and emits one JSONL
 *   `pair_result` per completed pair so the Python SPRT judge can early-stop immediately!
 *
 * Control protocol on stdin (from Python judge):
 *   {"type": "run_pair", "pair_id": 0, "seed": [1234, 5678, 9012, 3456]}
 *   {"type": "quit"}
 *
 * Output protocol on stdout (to Python judge):
 *   {"type": "ready", "candidate": {...}, "champion": {...}}
 *   {"type": "pair_result", "pair_id": 0, "score_g1": 1.0, "score_g2": 0.0, "game1": {...}, "game2": {...}}
 */

import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import path from "node:path";
import { pathToFileURL } from "node:url";

function parseArgs(argv) {
  const out = {};
  for (let i = 2; i < argv.length; i++) {
    if (argv[i].startsWith("--")) {
      const k = argv[i].slice(2);
      const v = argv[i + 1];
      out[k] = v;
      i++;
    }
  }
  return out;
}

class StdioPlayerClient {
  constructor(label, cmdArgs, cwd, env, timeoutMs) {
    this.label = label;
    this.timeoutMs = timeoutMs;
    this.pending = new Map(); // battle_id -> { resolve, reject, timer }
    this.readyPromise = null;
    this.dead = false;

    const [exe, ...args] = cmdArgs;
    this.proc = spawn(exe, args, {
      cwd: cwd || undefined,
      env: { ...process.env, ...(env || {}) },
      stdio: ["pipe", "pipe", "pipe"],
    });

    this.stderrBuf = [];
    this.proc.stderr.on("data", (chunk) => {
      const text = chunk.toString("utf8");
      if (this.stderrBuf.length < 200) this.stderrBuf.push(text);
    });

    const rl = createInterface({ input: this.proc.stdout });
    let resolveReady;
    let rejectReady;
    this.readyPromise = new Promise((res, rej) => {
      resolveReady = res;
      rejectReady = rej;
    });

    const readyTimer = setTimeout(() => {
      rejectReady(new Error(`${label} timed out waiting for ready handshake`));
    }, Math.max(60000, timeoutMs * 2));

    rl.on("line", (line) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let msg;
      try {
        msg = JSON.parse(trimmed);
      } catch {
        return;
      }
      if (msg.type === "ready") {
        clearTimeout(readyTimer);
        resolveReady(msg);
        return;
      }
      const bid = msg.battle_id;
      if (bid && this.pending.has(bid)) {
        const entry = this.pending.get(bid);
        this.pending.delete(bid);
        clearTimeout(entry.timer);
        if (msg.type === "error") {
          entry.reject(new Error(`${label} error: ${msg.message}`));
        } else {
          entry.resolve(msg);
        }
      }
    });

    this.proc.on("exit", (code, sig) => {
      this.dead = true;
      clearTimeout(readyTimer);
      const err = new Error(
        `${label} exited unexpectedly (code=${code}, sig=${sig}): ${this.stderrBuf.slice(-5).join("")}`
      );
      rejectReady(err);
      for (const [, entry] of this.pending.entries()) {
        clearTimeout(entry.timer);
        entry.reject(err);
      }
      this.pending.clear();
    });
  }

  send(obj) {
    if (this.dead) throw new Error(`${this.label} process is closed`);
    this.proc.stdin.write(JSON.stringify(obj) + "\n");
  }

  async initBattle(battleId, role, format, username) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(battleId);
        reject(new Error(`${this.label} init timeout for ${battleId}`));
      }, this.timeoutMs);
      this.pending.set(battleId, { resolve, reject, timer });
      this.send({ type: "init", battle_id: battleId, role, format, username });
    });
  }

  sendProtocol(battleId, lines) {
    if (lines.length === 0) return;
    this.send({ type: "protocol", battle_id: battleId, lines });
  }

  async requestChoice(battleId, reqObj) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(battleId);
        reject(new Error(`${this.label} choice timeout (${this.timeoutMs}ms) on ${battleId}`));
      }, this.timeoutMs);
      this.pending.set(battleId, { resolve, reject, timer });
      this.send({ type: "request", battle_id: battleId, request: reqObj });
    });
  }

  endBattle(battleId) {
    if (!this.dead) {
      try {
        this.send({ type: "end", battle_id: battleId });
      } catch {
        // ignore during teardown
      }
    }
  }

  async quit() {
    if (this.dead) return;
    try {
      this.send({ type: "quit" });
      this.proc.stdin.end();
    } catch {
      // ignore
    }
    await new Promise((res) => {
      const t = setTimeout(() => {
        try {
          this.proc.kill("SIGKILL");
        } catch {}
        res();
      }, 3000);
      this.proc.once("exit", () => {
        clearTimeout(t);
        res();
      });
    });
  }
}

async function runSingleBattle({
  BattleStreams,
  battleId,
  format,
  seed,
  p1Client,
  p2Client,
  p1Name,
  p2Name,
  maxTurns = 250,
}) {
  const rawStream = new BattleStreams.BattleStream();
  const streams = BattleStreams.getPlayerStreams(rawStream);

  await p1Client.initBattle(battleId, "p1", format, p1Name);
  await p2Client.initBattle(battleId, "p2", format, p2Name);

  let winner = null;
  let turns = 0;
  let error = null;
  let done = false;

  const finish = (w, err = null, forceCmd = null) => {
    if (done) return;
    done = true;
    winner = w;
    error = err;
    if (forceCmd) {
      try {
        void streams.omniscient.write(forceCmd);
      } catch {}
    }
  };

  async function pumpSide(role, stream, client, oppName) {
    try {
      for await (const chunk of stream) {
        if (done) continue;
        const lines = chunk.split("\n").filter((l) => l.length > 0);
        const protoLines = [];
        let reqObj = null;

        for (const ln of lines) {
          if (ln.startsWith("|request|")) {
            const raw = ln.slice("|request|".length).trim();
            if (raw) {
              try {
                reqObj = JSON.parse(raw);
              } catch {}
            }
          } else {
            if (ln.startsWith("|turn|")) {
              const t = parseInt(ln.split("|")[2], 10);
              if (!Number.isNaN(t)) turns = Math.max(turns, t);
              if (turns > maxTurns) {
                finish("tie", "max_turns_exceeded", ">forcetie");
                break;
              }
            } else if (ln.startsWith("|win|")) {
              finish(ln.slice("|win|".length).trim(), null, null);
            } else if (ln === "|tie") {
              finish("tie", null, null);
            } else if (ln.startsWith("|error|")) {
              if (ln.includes("[Invalid choice]")) {
                finish(oppName, `invalid_choice_${role}: ${ln}`, `>forcelose ${role}`);
                break;
              }
            }
            protoLines.push(ln);
          }
        }

        if (protoLines.length > 0 && !done) {
          client.sendProtocol(battleId, protoLines);
        }
        if (reqObj && !done) {
          if (reqObj.wait) continue;
          try {
            const reply = await client.requestChoice(battleId, reqObj);
            if (!done && reply && reply.type === "choice" && reply.choice) {
              void stream.write(reply.choice);
            }
          } catch (exc) {
            finish(oppName, `${role}_error: ${exc.message}`, `>forcelose ${role}`);
          }
        }
      }
    } catch (exc) {
      if (!done) finish(oppName, `${role}_stream_error: ${exc.message}`, `>forcelose ${role}`);
    }
  }

  const p1Task = pumpSide("p1", streams.p1, p1Client, p2Name);
  const p2Task = pumpSide("p2", streams.p2, p2Client, p1Name);

  const spec = { formatid: format, seed };
  void streams.omniscient.write(
    `>start ${JSON.stringify(spec)}\n` +
      `>player p1 ${JSON.stringify({ name: p1Name, seed: [seed[0], seed[1], seed[2] ^ 1, seed[3] ^ 2] })}\n` +
      `>player p2 ${JSON.stringify({ name: p2Name, seed: [seed[0] ^ 3, seed[1] ^ 4, seed[2], seed[3]] })}`
  );

  await Promise.allSettled([p1Task, p2Task]);
  p1Client.endBattle(battleId);
  p2Client.endBattle(battleId);

  return { winner: winner || "tie", turns, error };
}

async function main() {
  const args = parseArgs(process.argv);
  const cfg = JSON.parse(args.config ? (await import("node:fs")).readFileSync(args.config, "utf8") : "{}");
  const showdownDir = cfg.showdown_dir;
  const format = cfg.format || "gen9randombattle";
  const timeoutMs = cfg.turn_timeout_ms || 15000;

  // Load Pokémon Showdown's BattleStreams from its built dist/sim/battle-stream.js
  const simPath = path.resolve(showdownDir, "dist", "sim", "battle-stream.js");
  const BattleStreamsMod = await import(pathToFileURL(simPath).href);
  const BattleStreams = BattleStreamsMod.default || BattleStreamsMod;

  const candClient = new StdioPlayerClient(
    "candidate",
    cfg.candidate_cmd,
    cfg.candidate_cwd,
    cfg.candidate_env,
    timeoutMs
  );
  const champClient = new StdioPlayerClient(
    "champion",
    cfg.champion_cmd,
    cfg.champion_cwd,
    cfg.champion_env,
    timeoutMs
  );

  const [candReady, champReady] = await Promise.all([candClient.readyPromise, champClient.readyPromise]);
  process.stdout.write(
    JSON.stringify({ type: "ready", candidate: candReady, champion: champReady }) + "\n"
  );

  const rl = createInterface({ input: process.stdin });
  const inFlight = new Set();

  const scoreForCandidate = (winnerName) => {
    if (winnerName === "Candidate") return 1.0;
    if (winnerName === "Champion") return 0.0;
    return 0.5;
  };

  for await (const rawLine of rl) {
    const line = rawLine.trim();
    if (!line) continue;
    let cmd;
    try {
      cmd = JSON.parse(line);
    } catch {
      continue;
    }
    if (cmd.type === "quit") break;

    if (cmd.type === "run_pair") {
      const pairId = cmd.pair_id;
      const seed = cmd.seed;
      const task = (async () => {
        // Mirrored pair: same fresh seed, swapped sides!
        const [g1, g2] = await Promise.all([
          runSingleBattle({
            BattleStreams,
            battleId: `pair_${pairId}_g1`,
            format,
            seed,
            p1Client: candClient,
            p2Client: champClient,
            p1Name: "Candidate",
            p2Name: "Champion",
          }),
          runSingleBattle({
            BattleStreams,
            battleId: `pair_${pairId}_g2`,
            format,
            seed,
            p1Client: champClient,
            p2Client: candClient,
            p1Name: "Champion",
            p2Name: "Candidate",
          }),
        ]);
        process.stdout.write(
          JSON.stringify({
            type: "pair_result",
            pair_id: pairId,
            score_g1: scoreForCandidate(g1.winner),
            score_g2: scoreForCandidate(g2.winner),
            game1: g1,
            game2: g2,
          }) + "\n"
        );
      })();
      inFlight.add(task);
      task.finally(() => inFlight.delete(task));
    }
  }

  await Promise.allSettled([...inFlight]);
  await Promise.all([candClient.quit(), champClient.quit()]);
  rl.close();
  process.exit(0);
}

main().catch((err) => {
  process.stderr.write(`battle_runner fatal: ${err.stack || err.message}\n`);
  process.exit(1);
});
