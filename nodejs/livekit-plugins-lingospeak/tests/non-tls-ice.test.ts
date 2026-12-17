/**
 * Tests for the opt-in non-TLS ICE server RTC configuration helpers.
 *
 * The filter keeps STUN and TURN over UDP or TCP from a server's
 * advertised ICE list and drops every TLS TURN (`turns:`) URL. This
 * sender never connects a room itself, so the default (not calling
 * the helpers) leaves the caller's room connect unchanged.
 */
import {
  ContinualGatheringPolicy,
  IceServer,
  IceTransportType,
} from "@livekit/rtc-node";
import { describe, expect, it } from "vitest";
import {
  filterNonTlsIceServers,
  nonTlsRtcConfig,
} from "../src/avatar-session.js";
import {
  filterNonTlsIceServers as indexFilterNonTlsIceServers,
  nonTlsRtcConfig as indexNonTlsRtcConfig,
} from "../src/index.js";

function serverList(): IceServer[] {
  return [
    new IceServer({ urls: ["stun:turn.example.test:3478"] }),
    new IceServer({
      urls: ["turn:turn.example.test:3478?transport=udp"],
      username: "participant-user",
      password: "participant-pass",
    }),
    new IceServer({
      urls: ["turn:turn.example.test:3478?transport=tcp"],
      username: "participant-user",
      password: "participant-pass",
    }),
    new IceServer({
      urls: ["turns:turn.example.test:5349?transport=tcp"],
      username: "participant-user",
      password: "participant-pass",
    }),
  ];
}

describe("filterNonTlsIceServers", () => {
  it("drops turns URLs and keeps STUN and TURN over UDP or TCP", () => {
    const filtered = filterNonTlsIceServers(serverList());

    expect(filtered.map((server) => server.urls)).toEqual([
      ["stun:turn.example.test:3478"],
      ["turn:turn.example.test:3478?transport=udp"],
      ["turn:turn.example.test:3478?transport=tcp"],
    ]);
    expect(filtered[1]?.username).toBe("participant-user");
    expect(filtered[1]?.password).toBe("participant-pass");
  });

  it("keeps the non-TLS URLs of a mixed server", () => {
    const filtered = filterNonTlsIceServers([
      new IceServer({
        urls: [
          "turns:turn.example.test:5349?transport=tcp",
          "turn:turn.example.test:3478?transport=tcp",
        ],
        username: "participant-user",
        password: "participant-pass",
      }),
    ]);

    expect(filtered.map((server) => server.urls)).toEqual([
      ["turn:turn.example.test:3478?transport=tcp"],
    ]);
    expect(filtered[0]?.username).toBe("participant-user");
  });

  it("does not mutate the input servers", () => {
    const servers = serverList();
    const before = servers.map((server) => [...server.urls]);

    filterNonTlsIceServers(servers);

    expect(servers.map((server) => server.urls)).toEqual(before);
  });
});

describe("nonTlsRtcConfig", () => {
  it("carries only the filtered servers with the default policies", () => {
    const config = nonTlsRtcConfig(serverList());

    expect(config.iceServers.flatMap((server) => server.urls)).toEqual([
      "stun:turn.example.test:3478",
      "turn:turn.example.test:3478?transport=udp",
      "turn:turn.example.test:3478?transport=tcp",
    ]);
    expect(config.iceTransportType).toBe(IceTransportType.TRANSPORT_ALL);
    expect(config.continualGatheringPolicy).toBe(
      ContinualGatheringPolicy.GATHER_CONTINUALLY,
    );
  });

  it("throws when every server is TLS TURN", () => {
    expect(() =>
      nonTlsRtcConfig([
        new IceServer({
          urls: ["turns:turn.example.test:5349?transport=tcp"],
          username: "participant-user",
          password: "participant-pass",
        }),
      ]),
    ).toThrow("no non-TLS ICE servers");
  });

  it("throws on empty input", () => {
    expect(() => nonTlsRtcConfig([])).toThrow("no non-TLS ICE servers");
  });

  it("is exported from the package index", () => {
    expect(indexFilterNonTlsIceServers).toBe(filterNonTlsIceServers);
    expect(indexNonTlsRtcConfig).toBe(nonTlsRtcConfig);
  });
});
