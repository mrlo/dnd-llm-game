// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";

import type { LoreDocument } from "../../types";
import { LorePanel } from "./LorePanel";

afterEach(cleanup);

const failed = {
  id: 4, filename: "book.pdf", status: "error", size_bytes: 2048, chunks: 0, error: "No text found."
} as LoreDocument;

test("a failed document can be retried, and deleting it asks first", async () => {
  const onRefresh = vi.fn(async () => undefined);
  const onDelete = vi.fn(async () => undefined);
  render(<LorePanel lore={[failed]} worker={null} onRefresh={onRefresh} onUpload={vi.fn()} onDelete={onDelete} />);
  expect(screen.getByText("No text found.")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Retry failed documents" }));
  expect(onRefresh).toHaveBeenCalledWith(true);
  await userEvent.click(screen.getByRole("button", { name: "Delete book.pdf" }));
  expect(onDelete).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Delete lore" }));
  expect(onDelete).toHaveBeenCalledWith(4);
});
