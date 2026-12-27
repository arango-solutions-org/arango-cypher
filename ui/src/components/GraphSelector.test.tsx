// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { NamedGraph } from "../api/client";
import GraphSelector from "./GraphSelector";

afterEach(cleanup);

// More than six graphs, so the selector shows its search box.
const GRAPHS: NamedGraph[] = Array.from({ length: 7 }, (_, i) => ({
  name: `graph${i}`,
  edgeDefinitions: [],
  vertexCollections: [],
  orphanCollections: [],
  collectionCount: 0,
}));

describe("GraphSelector", () => {
  it("starts each opening with an empty search", () => {
    render(<GraphSelector graphs={GRAPHS} loading={false} selection={null} onSelect={vi.fn()} />);
    const pill = screen.getByRole("button", { name: /graph/i });

    fireEvent.click(pill);
    const search = screen.getByPlaceholderText("Search 7 graphs…");
    fireEvent.change(search, { target: { value: "graph3" } });
    expect(screen.queryByText("graph4")).toBeNull();
    expect(screen.getByText("graph3")).toBeTruthy();

    fireEvent.click(pill);
    expect(screen.queryByPlaceholderText("Search 7 graphs…")).toBeNull();

    fireEvent.click(pill);
    expect((screen.getByPlaceholderText("Search 7 graphs…") as HTMLInputElement).value).toBe("");
    expect(screen.getByText("graph4")).toBeTruthy();
  });
});
