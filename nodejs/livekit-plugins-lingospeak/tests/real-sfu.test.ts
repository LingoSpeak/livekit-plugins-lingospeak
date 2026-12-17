/**
 * Real-SFU Node sender test (P4.1 slice 4).
 *
 * Spawns a loopback `livekit-server` and the shipped Python avatar worker
 * (cross-process fixture `tests/fixtures/python_receiver_runner.py`, which
 * builds `_make_runner` with a recording fake engine) in one room, then
 * drives it with the Node sender over the frozen P0.1 byte stream:
 * `pushPcm` / `flushSegment` for audio segments, `clear()` for the
 * interrupt RPC, `setState()` for listening state. The Python receiver in
 * the fixture is the shipped sender-binding behaviour, so an unbound Node
 * participant streaming the same wire format must be ignored.
 *
 * Sender tokens are least-privilege: `canPublishData` only (`canPublish`
 * and `canSubscribe` false). A third, subscribing participant verifies the
 * avatar tracks actually arrive. The suite skips cleanly when no
 * `livekit-server` binary exists (set `LIVEKIT_SERVER_BIN` or put the
 * binary on PATH); the allocator and skip-reporting unit cases below run
 * regardless. Ports mirror the Python harness (`allocate_ports` in
 * `test_real_sfu_two_agent.py`): `LIVEKIT_SERVER_PORT` pin plus offsets,
 * else a free block inside 21400-21499.
 */
import { spawnSync } from "node:child_process";
import type { ChildProcess } from "node:child_process";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { closeSync, existsSync, mkdtempSync, openSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createSocket } from "node:dgram";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { EventEmitter } from "node:events";
import { initializeLogger } from "@livekit/agents";
import type { AgentSession, AgentState, UserState } from "@livekit/agents";
import { AudioStream, Room, RoomEvent, VideoStream } from "@livekit/rtc-node";
import type { RemoteTrackPublication, RemoteTrack } from "@livekit/rtc-node";
import { AccessToken } from "livekit-server-sdk";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { LingospeakAvatarSession } from "../src/avatar-session.js";
import {
  AUDIO_STREAM_TOPIC,
  RPC_CLEAR_BUFFER,
  RPC_SET_STATE,
} from "../src/constants.js";

initializeLogger({ pretty: false, level: "silent" });

const TESTS_DIR = dirname(fileURLToPath(import.meta.url));
const PACKAGE_DIR = resolve(TESTS_DIR, "..");
const REPO_ROOT = resolve(TESTS_DIR, "../../..");
const FIXTURE_PATH = join(TESTS_DIR, "fixtures/python_receiver_runner.py");

const BOUND = "agent-bound";
const OTHER = "agent-other";
const SUBSCRIBER = "agent-subscriber";
const AVATAR = "lingospeak-avatar";
const BOUND_RATE = 16000;
const BOUND_SECONDS = 0.4;
const OTHER_RATE = 24000;
const OTHER_SECONDS = 1.0;

/**
 * The livekit-server binary from `LIVEKIT_SERVER_BIN` or PATH, else null.
 * Mirrors `server_binary()` in the Python real-SFU harness.
 */
function resolveServerBinary(env: NodeJS.ProcessEnv): string | null {
  const configured = env.LIVEKIT_SERVER_BIN;
  if (configured) {
    return existsSync(configured) ? configured : null;
  }
  const pathValue = env.PATH ?? "";
  for (const dir of pathValue.split(":")) {
    if (dir === "") continue;
    const candidate = join(dir, "livekit-server");
    if (existsSync(candidate)) {
      return candidate;
    }
  }
  return null;
}

const SERVER_BINARY = resolveServerBinary(process.env);

/**
 * Loopback-only server invocation for the throwaway local server.
 * Mirrors `_server_command` in the Python real-SFU harness.
 *
 * `--bind` restricts the signalling listener, `--node-ip` restricts the
 * advertised IPv4 ICE candidates, and the IPv6 node IP env var restricts
 * the advertised IPv6 candidates. Without these the server advertises a
 * candidate per host interface address (LAN IPv4, ULA IPv6) and binds a
 * UDP socket per candidate per transport, which exhausts the four-port
 * range from `allocatePorts` once a host has more than one address:
 * later participants can be left with no `udp4` candidate and time out.
 */
function serverCommand(
  configPath: string,
  env: NodeJS.ProcessEnv = process.env,
): { args: string[]; env: NodeJS.ProcessEnv } {
  return {
    args: ["--bind", "127.0.0.1", "--node-ip", "127.0.0.1", "--config", configPath],
    env: { ...env, LIVEKIT_RTC_NODE_IP_IPV6: "::1" },
  };
}

function portFree(port: number, tcp: boolean): Promise<boolean> {
  return new Promise((resolvePort) => {
    let settled = false;
    const done = (free: boolean) => {
      if (!settled) {
        settled = true;
        resolvePort(free);
      }
    };
    if (tcp) {
      const server = createServer();
      server.once("error", () => done(false));
      server.listen(port, "127.0.0.1", () => {
        server.close(() => done(true));
      });
    } else {
      const socket = createSocket({ type: "udp4" });
      socket.once("error", () => {
        socket.close();
        done(false);
      });
      socket.bind(port, "127.0.0.1", () => {
        socket.close(() => done(true));
      });
    }
  });
}

export interface AllocatedPorts {
  wsPort: number;
  udpFirst: number;
  udpLast: number;
  tcpPort: number;
}

/**
 * Mirrors Python `allocate_ports`: returns (signalling, udp_first,
 * udp_last, rtc_tcp). Pins to `LIVEKIT_SERVER_PORT` plus the next ports
 * when set; otherwise a free six-port block inside 21400-21499.
 */
async function allocatePorts(env: NodeJS.ProcessEnv): Promise<AllocatedPorts> {
  const pinned = env.LIVEKIT_SERVER_PORT;
  if (pinned) {
    const base = Number.parseInt(pinned, 10);
    const ports = [base, base + 1, base + 2, base + 3, base + 4, base + 5];
    for (let i = 0; i < ports.length; i += 1) {
      if (!(await portFree(ports[i]!, i === 0 || i === 5))) {
        throw new Error(`port ${ports[i]} pinned by LIVEKIT_SERVER_PORT is in use`);
      }
    }
    return { wsPort: base, udpFirst: base + 1, udpLast: base + 4, tcpPort: base + 5 };
  }
  const start = 21400 + (process.pid % 40);
  const ordered: number[] = [];
  for (let p = start; p <= 21494; p += 1) ordered.push(p);
  for (let p = 21400; p < start; p += 1) ordered.push(p);
  for (const base of ordered) {
    let allFree = true;
    for (let i = 0; i < 6; i += 1) {
      if (!(await portFree(base + i, i === 0 || i === 5))) {
        allFree = false;
        break;
      }
    }
    if (allFree) {
      return { wsPort: base, udpFirst: base + 1, udpLast: base + 4, tcpPort: base + 5 };
    }
  }
  throw new Error("no free six-port block in 21400-21499 for the local LiveKit server");
}

async function mintToken(
  apiKey: string,
  apiSecret: string,
  identity: string,
  room: string,
  grants: {
    canPublish?: boolean;
    canSubscribe?: boolean;
    canPublishData?: boolean;
  },
): Promise<string> {
  const token = new AccessToken(apiKey, apiSecret, { identity, name: identity });
  token.addGrant({ roomJoin: true, room, ...grants });
  return token.toJwt();
}

function decodeGrants(token: string): Record<string, unknown> {
  const payload = token.split(".")[1]!;
  const json = Buffer.from(payload, "base64url").toString("utf8");
  return (JSON.parse(json) as { video: Record<string, unknown> }).video;
}

interface FixtureEvent {
  event: string;
  count?: number;
  rate?: number;
  interrupts?: number;
  code?: number;
}

function readFixtureEvents(jsonlPath: string): FixtureEvent[] {
  if (!existsSync(jsonlPath)) {
    return [];
  }
  const events: FixtureEvent[] = [];
  for (const line of readFileSync(jsonlPath, "utf8").split("\n")) {
    if (line.trim() === "") continue;
    try {
      events.push(JSON.parse(line) as FixtureEvent);
    } catch {
      // A partially flushed final line from a just-killed fixture.
    }
  }
  return events;
}

function feedTotals(events: FixtureEvent[]): { total: number; rates: Set<number> } {
  let total = 0;
  const rates = new Set<number>();
  for (const e of events) {
    if (e.event === "feed") {
      total += e.count ?? 0;
      rates.add(e.rate ?? 0);
    }
  }
  return { total, rates };
}

function countEvents(events: FixtureEvent[], name: string): number {
  return events.filter((e) => e.event === name).length;
}

function interruptTotal(events: FixtureEvent[]): number {
  let total = 0;
  for (const e of events) {
    if (e.event === "interrupt") {
      total = e.interrupts ?? total;
    }
  }
  return total;
}

function stateCodes(events: FixtureEvent[]): number[] {
  return events.filter((e) => e.event === "set_state").map((e) => e.code ?? -1);
}

async function waitUntil(
  predicate: () => boolean,
  timeoutMs: number,
  what: string,
  diagnostics: () => string = () => "",
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) {
      return;
    }
    await delay(100);
  }
  const extra = diagnostics();
  throw new Error(`timed out waiting for ${what}${extra === "" ? "" : `: ${extra}`}`);
}

function toneInt16(rate: number, seconds: number): Int16Array {
  const total = Math.round(rate * seconds);
  const out = new Int16Array(total);
  for (let i = 0; i < total; i += 1) {
    out[i] = Math.round(0.3 * 32767 * Math.sin((2 * Math.PI * 300 * i) / rate));
  }
  return out;
}

/** Minimal AgentSession stand-in, same shape as `avatar-session.test.ts`. */
class FakeAgentSession extends EventEmitter {
  _started = false;
  output: { audio: unknown } = { audio: null };
  userState: UserState = "listening";
  agentState: AgentState = "initializing";

  emitUserState(newState: UserState): void {
    const oldState = this.userState;
    this.userState = newState;
    this.emit("user_state_changed", {
      type: "user_state_changed",
      oldState,
      newState,
      createdAt: Date.now(),
    });
  }

  emitAgentState(newState: AgentState): void {
    const oldState = this.agentState;
    this.agentState = newState;
    this.emit("agent_state_changed", {
      type: "agent_state_changed",
      oldState,
      newState,
      createdAt: Date.now(),
    });
  }
}

/** Counts the avatar tracks one subscribing participant actually receives. */
class TrackCounter {
  videoFrames = 0;
  audioFrames = 0;
  loudAudioSamples = 0;
  readonly codecs: string[] = [];
  readonly #readers: Array<ReadableStreamDefaultReader<unknown>> = [];
  #closed = false;

  attach(room: Room): void {
    room.on(
      RoomEvent.TrackSubscribed,
      (track: RemoteTrack, publication: RemoteTrackPublication, participant) => {
        if (participant.identity !== AVATAR) {
          return;
        }
        this.codecs.push(publication.mimeType ?? "");
        if (track.kind === 1) {
          void this.#countAudio(new AudioStream(track));
        } else if (track.kind === 2) {
          void this.#countVideo(new VideoStream(track));
        }
      },
    );
  }

  async #countAudio(stream: AudioStream): Promise<void> {
    const reader = stream.getReader() as ReadableStreamDefaultReader<unknown>;
    this.#readers.push(reader);
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) return;
        const frame = value as { data: Int16Array; samplesPerChannel: number };
        this.audioFrames += 1;
        let loud = false;
        for (const sample of frame.data) {
          if (Math.abs(sample) > 1000) {
            loud = true;
            break;
          }
        }
        if (loud) {
          this.loudAudioSamples += frame.samplesPerChannel;
        }
      }
    } catch {
      // Reader cancelled during teardown.
    }
  }

  async #countVideo(stream: VideoStream): Promise<void> {
    const reader = stream.getReader() as ReadableStreamDefaultReader<unknown>;
    this.#readers.push(reader);
    try {
      for (;;) {
        const { done } = await reader.read();
        if (done) return;
        this.videoFrames += 1;
      }
    } catch {
      // Reader cancelled during teardown.
    }
  }

  async close(): Promise<void> {
    this.#closed = true;
    for (const reader of this.#readers) {
      try {
        await reader.cancel();
      } catch {
        // Already released.
      }
    }
    this.#readers.length = 0;
  }

  get closed(): boolean {
    return this.#closed;
  }
}

function pythonBinary(): string {
  const configured = process.env.LINGOSPEAK_REAL_SFU_PYTHON;
  if (configured) {
    return configured;
  }
  const venvPython = join(REPO_ROOT, ".venv/bin/python");
  if (existsSync(venvPython)) {
    return venvPython;
  }
  return "python3";
}

async function stopProcess(child: ChildProcess, name: string): Promise<void> {
  if (child.exitCode !== null) {
    return;
  }
  child.kill("SIGTERM");
  const exited = await Promise.race([
    new Promise<boolean>((r) => child.once("exit", () => r(true))),
    delay(10_000).then(() => false),
  ]);
  if (!exited) {
    child.kill("SIGKILL");
    await new Promise<void>((r) => child.once("exit", () => r()));
  }
  void name;
}

describe("real-SFU harness units", () => {
  it("the server command is loopback only", () => {
    const { args, env } = serverCommand("/tmp/livekit.yaml", {});
    expect(args[args.indexOf("--bind") + 1]).toBe("127.0.0.1");
    expect(args[args.indexOf("--node-ip") + 1]).toBe("127.0.0.1");
    expect(env.LIVEKIT_RTC_NODE_IP_IPV6).toBe("::1");
  });

  it("reports a missing server binary instead of inventing one", () => {
    expect(
      resolveServerBinary({ LIVEKIT_SERVER_BIN: "/nonexistent/livekit-server" }),
    ).toBeNull();
  });

  it("allocated ports stay in the local range", async () => {
    const ports = await allocatePorts({});
    for (const port of [ports.wsPort, ports.udpFirst, ports.udpLast, ports.tcpPort]) {
      expect(port).toBeGreaterThanOrEqual(21400);
      expect(port).toBeLessThanOrEqual(21499);
    }
  });

  it("the fixture lives in the test tree the build excludes", () => {
    // The Node package build includes only src/; tests (including the
    // Python fixture under tests/fixtures/) never ship. The boundary
    // suite pins the scanner-side exemption for the same tree.
    const buildConfig = JSON.parse(
      readFileSync(join(PACKAGE_DIR, "tsconfig.build.json"), "utf8"),
    ) as { include?: string[] };
    expect(buildConfig.include).toEqual(["src/**/*.ts"]);
    expect(FIXTURE_PATH.startsWith(join(TESTS_DIR, "fixtures"))).toBe(true);
    const manifest = JSON.parse(readFileSync(join(PACKAGE_DIR, "package.json"), "utf8")) as {
      files?: string[];
    };
    expect(manifest.files).not.toContain("tests");
  });
});

describe.skipIf(SERVER_BINARY === null)(
  "Node sender against a real SFU and the Python avatar worker",
  () => {
    let tmpDir = "";
    let server: ChildProcess | null = null;
    let fixture: ChildProcess | null = null;
    let jsonlPath = "";
    let fixtureStderr = "";
    let apiKey = "";
    let apiSecret = "";
    let tokens: Record<string, string> = {};
    const rooms: Room[] = [];
    let boundRoom: Room | null = null;
    let otherRoom: Room | null = null;
    let subscriberRoom: Room | null = null;
    let session: LingospeakAvatarSession | null = null;
    let fakeAgent: FakeAgentSession | null = null;
    const counter = new TrackCounter();
    const playbackOrder: string[] = [];
    const finishedEvents: Array<{ playbackPosition: number; interrupted: boolean }> = [];

    const events = (): FixtureEvent[] => readFixtureEvents(jsonlPath);
    const diagnostics = (): string =>
      `fixture events=${JSON.stringify(events().slice(-12))} ` +
      `fixture stderr tail=${fixtureStderr.slice(-600)}`;
    const senderGrants = {
      canPublish: false,
      canSubscribe: false,
      canPublishData: true,
    } as const;

    beforeAll(async () => {
      tmpDir = mkdtempSync(join(tmpdir(), "lingospeak-node-real-sfu-"));
      jsonlPath = join(tmpDir, "fixture.jsonl");
      const ports = await allocatePorts(process.env);
      apiKey = `test-${randomBytes(8).toString("hex")}`;
      apiSecret = randomBytes(32).toString("hex");
      const configPath = join(tmpDir, "livekit.yaml");
      writeFileSync(
        configPath,
        [
          `port: ${ports.wsPort}`,
          "rtc:",
          `  tcp_port: ${ports.tcpPort}`,
          `  port_range_start: ${ports.udpFirst}`,
          `  port_range_end: ${ports.udpLast}`,
          "  use_external_ip: false",
          "keys:",
          `  ${apiKey}: ${apiSecret}`,
          "",
        ].join("\n"),
        "utf8",
      );
      const logPath = join(tmpDir, "livekit-server.log");
      const logFd = openSync(logPath, "w");
      const { args: serverArgs, env: serverEnv } = serverCommand(configPath);
      server = spawn(SERVER_BINARY!, serverArgs, {
        stdio: ["ignore", logFd, logFd],
        detached: true,
        env: serverEnv,
      });
      closeSync(logFd);
      const url = `ws://127.0.0.1:${ports.wsPort}`;
      try {
        let healthy = false;
        const deadline = Date.now() + 20_000;
        while (Date.now() < deadline && !healthy) {
          if (server.exitCode !== null) {
            throw new Error(
              `livekit-server exited early:\n${readFileSync(logPath, "utf8").slice(-2000)}`,
            );
          }
          try {
            const response = await fetch(`http://127.0.0.1:${ports.wsPort}/`);
            healthy = response.status === 200;
          } catch {
            await delay(200);
          }
        }
        if (!healthy) {
          throw new Error("livekit-server did not become healthy within 20s");
        }

        const roomName = `real-sfu-${randomBytes(4).toString("hex")}`;
        tokens = {
          bound: await mintToken(apiKey, apiSecret, BOUND, roomName, senderGrants),
          other: await mintToken(apiKey, apiSecret, OTHER, roomName, senderGrants),
          subscriber: await mintToken(apiKey, apiSecret, SUBSCRIBER, roomName, {
            canPublish: false,
            canSubscribe: true,
            canPublishData: false,
          }),
          avatar: await mintToken(apiKey, apiSecret, AVATAR, roomName, {
            canPublish: true,
            canSubscribe: false,
            canPublishData: true,
          }),
        };
        const avatarGrants = decodeGrants(tokens.avatar!);
        expect(avatarGrants.canPublish).toBe(true);
        expect(avatarGrants.canSubscribe).toBe(false);
        expect(avatarGrants.canPublishData).toBe(true);
        for (const senderToken of [tokens.bound, tokens.other]) {
          const grants = decodeGrants(senderToken!);
          expect(grants.canPublish).toBe(false);
          expect(grants.canSubscribe).toBe(false);
          expect(grants.canPublishData).toBe(true);
        }

        // Spawn the Python fixture (the shipped `_make_runner` worker with
        // a recording engine, sender-bound to the bound participant).
        const python = pythonBinary();
        const pythonTestsDir = join(
          TESTS_DIR,
          "..",
          "..",
          "..",
          "python",
          "livekit-plugins-lingospeak",
          "tests",
        );
        const probe = spawnSync(python, [
          "-c",
          `import sys; sys.path.insert(0, ${JSON.stringify(pythonTestsDir)}); ` +
            "import pytest; from test_unit import FakeEngine; import livekit.plugins.lingospeak",
        ]);
        if (probe.status !== 0) {
          throw new Error(
            `Python fixture interpreter ${python} cannot import the fixture dependencies ` +
              "(plugin, pytest, test_unit FakeEngine); " +
              "install the Python package and test requirements into that interpreter (see the Python README Development section)",
          );
        }
        fixture = spawn(
          python,
          [FIXTURE_PATH, jsonlPath, BOUND],
          {
            env: {
              ...process.env,
              LIVEKIT_URL: url,
              LIVEKIT_TOKEN: tokens.avatar,
            },
            stdio: ["ignore", "pipe", "pipe"],
          },
        );
        fixture.stderr?.on("data", (chunk: Buffer) => {
          fixtureStderr = (fixtureStderr + chunk.toString("utf8")).slice(-8000);
        });
        fixture.stdout?.on("data", () => undefined);
        // The fixture's receiver waits for the bound sender participant
        // inside runner.start(), so the Node rooms join between the
        // fixture's `connected` and `ready` records (same ordering as
        // the Python harness).
        await waitUntil(
          () => countEvents(events(), "connected") === 1,
          30_000,
          "Python fixture room join",
          diagnostics,
        );

        otherRoom = new Room();
        await otherRoom.connect(url, tokens.other!);
        rooms.push(otherRoom);

        boundRoom = new Room();
        await boundRoom.connect(url, tokens.bound!);
        rooms.push(boundRoom);

        subscriberRoom = new Room();
        counter.attach(subscriberRoom);
        await subscriberRoom.connect(url, tokens.subscriber!);
        rooms.push(subscriberRoom);

        await waitUntil(
          () => countEvents(events(), "ready") === 1,
          30_000,
          "Python fixture runner start",
          diagnostics,
        );

        await waitUntil(
          () =>
            subscriberRoom!.remoteParticipants.has(AVATAR) &&
            (subscriberRoom!.remoteParticipants.get(AVATAR)?.trackPublications.size ?? 0) > 0,
          20_000,
          "avatar publications visible to the subscriber",
          diagnostics,
        );

        fakeAgent = new FakeAgentSession();
        session = new LingospeakAvatarSession();
        await session.start(
          fakeAgent as unknown as AgentSession,
          boundRoom as Room,
        );
        const output = session.audioOutput;
        if (output === null) {
          throw new Error("session.start() did not wire an audio output");
        }
        output.on("playbackStarted", () => {
          playbackOrder.push("started");
        });
        output.on("playbackFinished", (event) => {
          playbackOrder.push("finished");
          finishedEvents.push({
            playbackPosition: event.playbackPosition,
            interrupted: event.interrupted,
          });
        });
      } catch (error) {
        throw error;
      }
    }, 120_000);

    afterAll(async () => {
      try {
        if (session !== null) {
          await session.aclose().catch(() => undefined);
        }
        await counter.close().catch(() => undefined);
        for (const room of rooms) {
          if (room.isConnected) {
            await room.disconnect().catch(() => undefined);
          }
        }
      } finally {
        if (fixture !== null) {
          await stopProcess(fixture, "python fixture").catch(() => undefined);
        }
        if (server !== null) {
          await stopProcess(server, "livekit-server").catch(() => undefined);
        }
        if (tmpDir !== "") {
          rmSync(tmpDir, { recursive: true, force: true });
        }
      }
    }, 120_000);

    function assertNoSecrets(): void {
      const participants = [
        ...(subscriberRoom?.remoteParticipants.values() ?? []),
        subscriberRoom?.localParticipant,
        boundRoom?.localParticipant,
        otherRoom?.localParticipant,
      ].filter((p) => p !== undefined);
      const blob = JSON.stringify(
        participants.map((p) => ({
          identity: p.identity,
          name: p.name,
          metadata: p.metadata,
          attributes: p.attributes,
        })),
      );
      for (const secret of [
        apiKey,
        apiSecret,
        tokens.bound,
        tokens.other,
        tokens.avatar,
        tokens.subscriber,
      ]) {
        expect(secret && secret.length > 0).toBe(true);
        expect(blob).not.toContain(secret!);
      }
      const avatar = subscriberRoom?.remoteParticipants.get(AVATAR);
      expect(avatar).toBeDefined();
      expect(avatar!.metadata).toBe("");
      expect(avatar!.attributes).toEqual({});
    }

    it("bound sender drives the avatar; unbound sender is ignored", async () => {
      expect(boundRoom!.localParticipant!.trackPublications.size).toBe(0);
      expect(otherRoom!.localParticipant!.trackPublications.size).toBe(0);
      assertNoSecrets();

      // Unbound participant: a full 1.0 s segment on the frozen wire
      // format plus a clear RPC. The shipped receiver must ignore both.
      const otherBytes = new Uint8Array(
        toneInt16(OTHER_RATE, OTHER_SECONDS).buffer,
      );
      const writer = await otherRoom!.localParticipant!.streamBytes({
        topic: AUDIO_STREAM_TOPIC,
        destinationIdentities: [AVATAR],
        attributes: { sample_rate: String(OTHER_RATE), num_channels: "1" },
      });
      const chunkBytes = OTHER_RATE * 2 * 100;
      for (let offset = 0; offset < otherBytes.byteLength; offset += chunkBytes) {
        await writer.write(otherBytes.subarray(offset, offset + chunkBytes));
      }
      await writer.close();
      const rejectedClear = await otherRoom!.localParticipant!.performRpc({
        destinationIdentity: AVATAR,
        method: RPC_CLEAR_BUFFER,
        payload: "",
        responseTimeout: 10_000,
      });
      expect(rejectedClear).toBe("reject");
      await delay(1_500);
      expect(feedTotals(events()).total).toBe(0);
      expect(countEvents(events(), "flush_tail")).toBe(0);
      expect(interruptTotal(events())).toBe(0);
      expect(playbackOrder).toEqual([]);
      expect(finishedEvents).toEqual([]);

      // Bound sender through the session PCM-first API.
      await session!.pushPcm(toneInt16(BOUND_RATE, BOUND_SECONDS), BOUND_RATE);
      await session!.flushSegment();
      await waitUntil(
        () => countEvents(events(), "flush_tail") === 1,
        20_000,
        "one flushed segment at the Python engine",
        diagnostics,
      );
      const feeds = feedTotals(events());
      expect(feeds.total).toBe(6400);
      expect(feeds.rates).toEqual(new Set([BOUND_RATE]));

      await waitUntil(
        () => finishedEvents.length === 1,
        20_000,
        "playback_finished from the avatar over the real wire",
        diagnostics,
      );
      expect(playbackOrder).toEqual(["started", "finished"]);
      expect(finishedEvents[0]!.interrupted).toBe(false);
      expect(finishedEvents[0]!.playbackPosition).toBeGreaterThan(0);
      expect(finishedEvents[0]!.playbackPosition).toBeLessThanOrEqual(BOUND_SECONDS);
      await waitUntil(
        () => session!.lastHeardMs > 0,
        5_000,
        "lastHeardMs updated from the worker finish event",
        diagnostics,
      );
      expect(session!.lastHeardMs).toBe(
        Math.round(finishedEvents[0]!.playbackPosition * 1000),
      );

      await waitUntil(
        () =>
          counter.videoFrames >= 5 &&
          counter.loudAudioSamples >= Math.round(48000 * BOUND_SECONDS * 0.5),
        20_000,
        "avatar audio and video received by the subscriber",
        diagnostics,
      );
      expect(counter.codecs.some((codec) => codec.includes("H264"))).toBe(true);
      assertNoSecrets();
    }, 120_000);

    it("clear() interrupts the open segment over the real wire", async () => {
      // Idle clear sends nothing: no interrupt reaches the engine.
      await session!.clear();
      await delay(500);
      expect(interruptTotal(events())).toBe(0);

      // Open a long segment without flushing, let the worker start
      // playing it, then interrupt with clear().
      await session!.pushPcm(toneInt16(16000, 3.0), 16000);
      await waitUntil(
        () => feedTotals(events()).total >= 6400 + 1600,
        20_000,
        "audio from the long segment reaching the engine",
        diagnostics,
      );
      await session!.clear();
      await waitUntil(
        () => interruptTotal(events()) >= 1,
        10_000,
        "engine interrupt from the bound clear",
        diagnostics,
      );
      // The discarded remainder of the stream is not fed to the engine
      // after the interrupt (the session flush closes the discarded
      // stream, whose segment end reaches the already-cleared engine).
      const feedsAtInterrupt = feedTotals(events()).total;
      await delay(500);
      expect(feedTotals(events()).total).toBe(feedsAtInterrupt);

      await waitUntil(
        () => finishedEvents.some((e) => e.interrupted),
        20_000,
        "interrupted playback_finished from the avatar",
        diagnostics,
      );
      const interrupted = finishedEvents.find((e) => e.interrupted)!;
      expect(interrupted.playbackPosition).toBeLessThan(3.0);
      expect(session!.lastHeardMs).toBe(
        Math.round(interrupted.playbackPosition * 1000),
      );

      // The next segment after the clear arrives intact and ends normally.
      const feedsBefore = feedTotals(events()).total;
      const flushTailsBefore = countEvents(events(), "flush_tail");
      await session!.pushPcm(toneInt16(BOUND_RATE, BOUND_SECONDS), BOUND_RATE);
      await session!.flushSegment();
      await waitUntil(
        () => countEvents(events(), "flush_tail") === flushTailsBefore + 1,
        20_000,
        "post-clear segment flushed at the Python engine",
        diagnostics,
      );
      await waitUntil(
        () => feedTotals(events()).total === feedsBefore + 6400,
        5_000,
        "post-clear segment feeds totalling only its own samples",
        diagnostics,
      );
      await waitUntil(
        () =>
          finishedEvents.filter((e) => !e.interrupted).length === 2,
        20_000,
        "normal playback_finished for the post-clear segment",
        diagnostics,
      );
    }, 120_000);

    it("clear() after flushSegment interrupts the flushed segment over the real wire", async () => {
      // Flush a long segment so the sender side is closed, let the
      // worker start playing it, then clear(): the interrupt must
      // still reach the flushed-but-unplayed remainder (G1).
      const interruptsBefore = interruptTotal(events());
      const interruptedBefore = finishedEvents.filter(
        (e) => e.interrupted,
      ).length;
      await session!.pushPcm(toneInt16(16000, 3.0), 16000);
      await session!.flushSegment();
      const feedsBefore = feedTotals(events()).total;
      await waitUntil(
        () => feedTotals(events()).total >= feedsBefore + 1600,
        20_000,
        "flushed segment starting to play at the engine",
        diagnostics,
      );
      await session!.clear();
      await waitUntil(
        () => interruptTotal(events()) === interruptsBefore + 1,
        10_000,
        "engine interrupt from the post-flush clear",
        diagnostics,
      );
      await waitUntil(
        () =>
          finishedEvents.filter((e) => e.interrupted).length >
          interruptedBefore,
        20_000,
        "interrupted playback_finished for the flushed segment",
        diagnostics,
      );
      const interrupted = finishedEvents.filter(
        (e) => e.interrupted,
      )[interruptedBefore]!;
      expect(interrupted).toBeDefined();
      expect(interrupted.playbackPosition).toBeLessThan(3.0);
      expect(session!.lastHeardMs).toBe(
        Math.round(interrupted.playbackPosition * 1000),
      );

      // The next segment after the post-flush clear arrives intact.
      const feedsAtSeg2 = feedTotals(events()).total;
      const flushTailsBefore = countEvents(events(), "flush_tail");
      const normalBefore = finishedEvents.filter(
        (e) => !e.interrupted,
      ).length;
      await session!.pushPcm(toneInt16(BOUND_RATE, BOUND_SECONDS), BOUND_RATE);
      await session!.flushSegment();
      await waitUntil(
        () => countEvents(events(), "flush_tail") === flushTailsBefore + 1,
        20_000,
        "post-clear segment flushed at the Python engine",
        diagnostics,
      );
      await waitUntil(
        () => feedTotals(events()).total === feedsAtSeg2 + 6400,
        5_000,
        "post-clear segment feeds totalling only its own samples",
        diagnostics,
      );
      await waitUntil(
        () =>
          finishedEvents.filter((e) => !e.interrupted).length ===
          normalBefore + 1,
        20_000,
        "normal playback_finished for the post-clear segment",
        diagnostics,
      );
      assertNoSecrets();
    }, 120_000);

    it("listening state reaches the worker from the bound sender only", async () => {
      expect(stateCodes(events())).toEqual([]);

      session!.setState("listening");
      await waitUntil(
        () => stateCodes(events()).includes(1),
        20_000,
        "listening state code 1 at the Python engine",
        diagnostics,
      );
      session!.setState("idle");
      await waitUntil(
        () => stateCodes(events()).join(",") === "1,0",
        20_000,
        "idle state code 0 after listening, in order",
        diagnostics,
      );

      // AgentSession auto-wiring through start(): user speaking maps to
      // listening on the worker, user listening maps back to idle.
      fakeAgent!.emitUserState("speaking");
      await waitUntil(
        () => stateCodes(events()).join(",") === "1,0,1",
        20_000,
        "wired listening state code at the Python engine",
        diagnostics,
      );
      fakeAgent!.emitUserState("listening");
      await waitUntil(
        () => stateCodes(events()).join(",") === "1,0,1,0",
        20_000,
        "wired idle state code at the Python engine",
        diagnostics,
      );

      // The unbound participant's set_state RPC is rejected by the worker.
      const rejected = await otherRoom!.localParticipant!.performRpc({
        destinationIdentity: AVATAR,
        method: RPC_SET_STATE,
        payload: "listening",
        responseTimeout: 10_000,
      });
      expect(rejected).toBe("reject");
      await delay(1_000);
      expect(stateCodes(events())).toEqual([1, 0, 1, 0]);
      assertNoSecrets();
    }, 120_000);
  },
);
