// @vitest-environment jsdom
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, test, vi } from "vitest";

import { ApiError, getJson, postJson, streamRequest } from "../lib/api";
import type { CampaignDetail, TypedStreamEvent } from "../types";
import { useCampaignPlay } from "./useCampaignPlay";

vi.mock("../lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/api")>()),
  getJson: vi.fn(),
  postJson: vi.fn(),
  streamRequest: vi.fn()
}));

const detail = {
  campaign: { id: 1 },
  turns: [],
  choices: [],
  pending_roll: null,
  recoverable_operation: null,
  opening: { status: "complete", idempotency_key: null, error: null, retryable: false },
  last_roll: null,
  encounter: null,
  world_state: {},
  turn_page: { has_more: true, next_cursor: "older", limit: 20 }
} as unknown as CampaignDetail;

const done = { name: "done", envelope: { data: { status: "complete" } } } as unknown as TypedStreamEvent;

async function ready() {
  const view = renderHook(() => useCampaignPlay(1));
  await waitFor(() => expect(view.result.current.detail).not.toBeNull());
  return view;
}

beforeEach(() => {
  vi.mocked(getJson).mockReset().mockResolvedValue(detail);
  vi.mocked(streamRequest).mockReset();
});

describe("useCampaignPlay", () => {
  test("sends an action and settles when the stream completes", async () => {
    vi.mocked(streamRequest).mockImplementation(async ({ onEvent }) => onEvent(done));
    const { result } = await ready();
    await act(() => result.current.submitAction("  Open the gate "));
    expect(vi.mocked(streamRequest).mock.calls[0]?.[0]).toMatchObject({
      path: "/campaigns/1/actions/stream",
      body: { content: "Open the gate" }
    });
    expect(result.current.state.streaming).toBe(false);
    expect(result.current.state.retry).toBeNull();
  });

  test("keeps the same idempotency key when retrying a dropped stream", async () => {
    vi.mocked(streamRequest)
      .mockRejectedValueOnce(new Error("connection lost"))
      .mockImplementation(async ({ onEvent }) => onEvent(done));
    const { result } = await ready();
    await act(() => result.current.submitAction("Wait"));
    expect(result.current.state.retry).not.toBeNull();
    await act(() => result.current.retry());
    const keys = vi.mocked(streamRequest).mock.calls.map((call) => call[0].idempotencyKey);
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBe(keys[1]);
    expect(result.current.state.retry).toBeNull();
  });

  test("a stream that ends without done is offered for retry", async () => {
    vi.mocked(streamRequest).mockResolvedValue(undefined);
    const { result } = await ready();
    await act(() => result.current.submitAction("Wait"));
    expect(result.current.state.retry).not.toBeNull();
    expect(result.current.state.error).toContain("without a completion state");
  });

  test("a rejected action is put back in the input, with no retry", async () => {
    vi.mocked(streamRequest).mockRejectedValue(
      new ApiError("Resolve the pending dice roll first.", 409, "conflict", false)
    );
    const { result } = await ready();
    await act(() => result.current.submitAction("Run"));
    expect(result.current.state.retry).toBeNull();
    expect(result.current.state.action).toBe("Run");
  });

  test("an action no die can change resolves without a prompt, once", async () => {
    vi.mocked(getJson).mockReset().mockResolvedValueOnce({
      ...detail,
      pending_roll: { id: 7, automatic: true, status: "pending" }
    } as unknown as CampaignDetail).mockResolvedValue(detail);
    vi.mocked(streamRequest).mockImplementation(async ({ onEvent }) => onEvent(done));
    const { result } = await ready();
    await waitFor(() => expect(result.current.state.pendingRoll).toBeNull());
    expect(vi.mocked(streamRequest).mock.calls.map((call) => call[0].path)).toEqual([
      "/campaigns/1/rolls/7/resolve/stream"
    ]);
  });

  test("choosing a no-dice action sends it and resolves it", async () => {
    const pending = { id: 9, automatic: true, status: "pending" };
    vi.mocked(getJson)
      .mockReset()
      .mockResolvedValueOnce(detail)
      .mockResolvedValueOnce({ ...detail, pending_roll: pending } as unknown as CampaignDetail)
      .mockResolvedValue(detail);
    vi.mocked(streamRequest).mockImplementation(async ({ path, onEvent }) => {
      if (path.includes("/encounters/")) {
        onEvent({ name: "roll_required", envelope: { data: pending } } as unknown as TypedStreamEvent);
        onEvent({ name: "done", envelope: { data: { status: "roll_required" } } } as unknown as TypedStreamEvent);
      } else onEvent(done);
    });
    const { result } = await ready();
    await act(() => result.current.submitCombatAction(3, "dodge", null));
    await waitFor(() => expect(streamRequest).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(result.current.state.pendingRoll).toBeNull());
  });

  test("an attack still waits for the player to roll", async () => {
    vi.mocked(getJson).mockReset().mockResolvedValue({
      ...detail,
      pending_roll: { id: 8, automatic: false, status: "pending" }
    } as unknown as CampaignDetail);
    const { result } = await ready();
    expect(result.current.hidePrompt).toBe(false);
    expect(streamRequest).not.toHaveBeenCalled();
  });

  test("loading older turns prepends them once", async () => {
    const turn = (id: number) => ({ id, campaign_id: 1, speaker: "DM", content: `t${id}`, created_at: "" });
    vi.mocked(getJson)
      .mockReset()
      .mockResolvedValueOnce({ ...detail, turns: [turn(2)] } as CampaignDetail)
      .mockResolvedValue({
        ...detail,
        turns: [turn(1), turn(2)],
        turn_page: { has_more: false, next_cursor: null, limit: 20 }
      } as CampaignDetail);
    const { result } = await ready();
    await act(() => result.current.loadOlderTurns());
    expect(result.current.detail?.turns.map((item) => item.id)).toEqual([1, 2]);
  });

  test("buying and learning post to the shop and ability routes", async () => {
    vi.mocked(postJson).mockReset().mockResolvedValue({});
    const { result } = await ready();
    await act(() => result.current.buyItem("healing potion"));
    await act(() => result.current.learnAbility(7, "thunderwave"));
    expect(vi.mocked(postJson).mock.calls).toEqual([
      ["/campaigns/1/shop/buy", { item: "healing potion" }],
      ["/campaigns/1/characters/7/abilities", { action_id: "thunderwave" }]
    ]);
  });
});
