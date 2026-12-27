// @vitest-environment jsdom
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SchemaGraph from "./SchemaGraph";

// jsdom has no ResizeObserver; the graph only needs observe/disconnect.
class NoopResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", NoopResizeObserver);
  // jsdom refuses to capture a synthetic pointer; a browser captures the real one.
  vi.spyOn(Element.prototype, "setPointerCapture").mockImplementation(() => undefined);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const MAPPING = {
  conceptualSchema: { entityTypes: ["Person"] },
  physicalMapping: { entities: { Person: { collectionName: "persons", style: "COLLECTION" } } },
};

describe("SchemaGraph", () => {
  it("shows the grabbing cursor only while dragging", () => {
    const { container } = render(<SchemaGraph mapping={MAPPING} />);
    const canvas = container.querySelector<HTMLDivElement>('[style*="cursor"]')!;
    expect(canvas.style.cursor).toBe("grab");

    fireEvent.pointerDown(canvas, { button: 0, clientX: 10, clientY: 10 });
    expect(canvas.style.cursor).toBe("grabbing");

    fireEvent.pointerUp(canvas);
    expect(canvas.style.cursor).toBe("grab");

    fireEvent.pointerDown(canvas, { button: 0, clientX: 10, clientY: 10 });
    fireEvent.pointerCancel(canvas);
    expect(canvas.style.cursor).toBe("grab");
  });

  it("asks for a mapping when there is none", () => {
    const { container } = render(<SchemaGraph mapping={{}} />);
    expect(container.textContent).toContain("Load a mapping to see the schema graph.");
  });
});
