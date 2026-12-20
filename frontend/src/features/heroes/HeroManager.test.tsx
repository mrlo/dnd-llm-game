// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";

import { HeroManager } from "./HeroManager";

afterEach(cleanup);

test("the inventory field accepts spaces and commas as typed", async () => {
  const onCreate = vi.fn(async () => undefined);
  render(<HeroManager heroes={[]} onCreate={onCreate} onUpdate={vi.fn()} onDelete={vi.fn()} />);
  await userEvent.click(screen.getByRole("button", { name: "Create hero" }));
  const inventory = screen.getByLabelText(/Starting inventory/);
  await userEvent.type(inventory, "long sword, rope");
  expect(inventory).toHaveValue("long sword, rope");
  await userEvent.type(screen.getAllByRole("textbox")[0]!, "Vale");
  await userEvent.click(screen.getByRole("button", { name: "Add Hero" }));
  expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({ inventory: ["long sword", "rope"] }));
});
