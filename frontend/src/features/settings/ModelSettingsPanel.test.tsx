// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";

import { getJson, patchJson } from "../../lib/api";
import { ModelSettingsPanel } from "./ModelSettingsPanel";

vi.mock("../../lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/api")>()),
  getJson: vi.fn(),
  patchJson: vi.fn()
}));

afterEach(cleanup);

const settings = {
  chat_model: "a", utility_model: "a", embed_model: "e", narration_style: "balanced",
  models: [], embedding_models: [], lore_document_count: 2, discovery_error: null,
  provider: { label: "Gemini", remote: true, embedding_remote: true, embedding_label: "Gemini" }
};

test("changing the embedding model asks before reindexing lore", async () => {
  vi.mocked(getJson).mockResolvedValue(settings);
  vi.mocked(patchJson).mockResolvedValue({ ...settings, embed_model: "f", reindex_queued: 2 });
  const onSaved = vi.fn();
  render(<ModelSettingsPanel onSaved={onSaved} />);
  const embeddings = await screen.findByLabelText("Lore embeddings");
  await userEvent.clear(embeddings);
  await userEvent.type(embeddings, "f");
  await userEvent.click(screen.getByRole("button", { name: "Save AI settings" }));
  expect(patchJson).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Save and reindex" }));
  expect(patchJson).toHaveBeenCalledWith("/settings/models", expect.objectContaining({ embed_model: "f", confirm_lore_reindex: true }));
  expect(onSaved).toHaveBeenCalledWith("2 lore documents queued for reindexing.");
});
