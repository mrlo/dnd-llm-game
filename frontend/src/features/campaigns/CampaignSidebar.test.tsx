// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";

import type { Campaign } from "../../types";
import { CampaignSidebar } from "./CampaignSidebar";

afterEach(cleanup);

const campaign = (id: number, title: string, archived: string | null) => ({
  id, title, tone: "grim", archived_at: archived, updated_at: new Date().toISOString()
}) as Campaign;

test("campaigns can be selected and archived ones restored", async () => {
  const onSelect = vi.fn();
  const onRestore = vi.fn();
  render(<CampaignSidebar campaigns={[campaign(1, "Open", null), campaign(2, "Old", "2026-01-01")]}
    activeId={1} collapsed={false} onSelect={onSelect} onRestore={onRestore}
    onCreate={vi.fn()} onToggleCollapsed={vi.fn()} />);
  await userEvent.click(screen.getByRole("button", { name: /Open/ }));
  expect(onSelect).toHaveBeenCalledWith(1);
  await userEvent.click(screen.getByText("Archived"));
  await userEvent.click(screen.getByRole("button", { name: "Restore Old" }));
  expect(onRestore).toHaveBeenCalledWith(2);
});

test("a backup file chosen from the sidebar is handed to the importer", async () => {
  const onImport = vi.fn();
  const { container } = render(<CampaignSidebar campaigns={[campaign(1, "Open", null)]}
    activeId={1} collapsed={false} onSelect={vi.fn()} onRestore={vi.fn()} onImport={onImport}
    onCreate={vi.fn()} onToggleCollapsed={vi.fn()} />);
  expect(screen.getByRole("button", { name: /Restore from backup/ })).toBeInTheDocument();
  const file = new File(["{}"], "backup.json", { type: "application/json" });
  await userEvent.upload(container.querySelector("input[type=file]") as HTMLInputElement, file);
  expect(onImport).toHaveBeenCalledWith(file);
});
