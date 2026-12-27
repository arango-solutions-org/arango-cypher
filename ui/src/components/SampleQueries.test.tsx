// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getSampleQueries, type SampleQuery } from "../api/client";
import SampleQueries from "./SampleQueries";

// Only the network call is replaced; it keeps the real function's signature.
vi.mock("../api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/client")>()),
  getSampleQueries: vi.fn(),
}));
const mockGetSampleQueries = vi.mocked(getSampleQueries);

afterEach(() => {
  cleanup();
  mockGetSampleQueries.mockReset();
});

const QUERIES: SampleQuery[] = [
  { id: "m1", description: "Movies by year", cypher: "MATCH (m:Movie) RETURN m", dataset: "movies" },
  { id: "n1", description: "Orders by customer", cypher: "MATCH (o:Order) RETURN o", dataset: "northwind" },
];

function byDataset(dataset?: string): Promise<{ queries: SampleQuery[] }> {
  return Promise.resolve({ queries: QUERIES.filter((q) => !dataset || q.dataset === dataset) });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

function renderPanel() {
  return render(<SampleQueries onSelect={vi.fn()} onClose={vi.fn()} />);
}

describe("SampleQueries", () => {
  it("lists the service's samples beside the built-in ones", async () => {
    mockGetSampleQueries.mockImplementation(byDataset);
    renderPanel();
    expect(await screen.findByText("Movies by year")).toBeTruthy();
    expect(screen.getByText("Find all people")).toBeTruthy();
    expect(mockGetSampleQueries).toHaveBeenCalledWith(undefined);
  });

  it("keeps every dataset choosable after one is chosen", async () => {
    mockGetSampleQueries.mockImplementation(byDataset);
    renderPanel();
    const select = (await screen.findByRole("combobox")) as HTMLSelectElement;

    fireEvent.change(select, { target: { value: "movies" } });
    await screen.findByText("Movies by year");
    expect(screen.queryByText("Orders by customer")).toBeNull();
    expect(mockGetSampleQueries).toHaveBeenLastCalledWith("movies");

    const options = Array.from(screen.getByRole<HTMLSelectElement>("combobox").options).map((o) => o.value);
    expect(options).toEqual(["", "movies", "northwind"]);
  });

  it("says when the service's samples could not be loaded", async () => {
    mockGetSampleQueries.mockRejectedValue(new Error("HTTP 503"));
    renderPanel();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("HTTP 503");
    expect(screen.getByText("Find all people")).toBeTruthy();
  });

  it("drops a response for a dataset that is no longer chosen", async () => {
    const slowMovies = deferred<{ queries: SampleQuery[] }>();
    mockGetSampleQueries.mockImplementation((dataset?: string) =>
      dataset === "movies" ? slowMovies.promise : byDataset(dataset),
    );
    renderPanel();
    const select = (await screen.findByRole("combobox")) as HTMLSelectElement;

    fireEvent.change(select, { target: { value: "movies" } });
    fireEvent.change(select, { target: { value: "northwind" } });
    await screen.findByText("Orders by customer");

    await act(async () => slowMovies.resolve({ queries: QUERIES.filter((q) => q.dataset === "movies") }));
    expect(screen.queryByText("Movies by year")).toBeNull();
    expect(screen.getByText("Orders by customer")).toBeTruthy();
  });
});
