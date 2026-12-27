// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ParameterPanel from "./ParameterPanel";

afterEach(cleanup);

const ONE = "MATCH (n) WHERE n.a = $a RETURN n";
const TWO = "MATCH (n) WHERE n.a = $a AND n.b = $b RETURN n";

function input(name: string): HTMLInputElement {
  const label = screen.getByText(`$${name}`);
  return label.parentElement!.querySelector("input")!;
}

describe("ParameterPanel", () => {
  it("renders nothing when the query names no parameter", () => {
    const { container } = render(<ParameterPanel cypher="RETURN 1" params={{}} onChange={vi.fn()} />);
    expect(container.innerHTML).toBe("");
  });

  it("fills each named parameter from its current value without echoing it back", () => {
    const onChange = vi.fn();
    render(<ParameterPanel cypher={ONE} params={{ a: 1 }} onChange={onChange} />);
    expect(input("a").value).toBe("1");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("sends the parsed value when a draft changes", () => {
    const onChange = vi.fn();
    render(<ParameterPanel cypher={ONE} params={{}} onChange={onChange} />);
    fireEvent.change(input("a"), { target: { value: "[1, 2]" } });
    expect(onChange).toHaveBeenLastCalledWith({ a: [1, 2] });
    fireEvent.change(input("a"), { target: { value: "plain text" } });
    expect(onChange).toHaveBeenLastCalledWith({ a: "plain text" });
  });

  it("keeps a typed draft and fills a newly named parameter when the query changes", () => {
    const { rerender } = render(<ParameterPanel cypher={ONE} params={{ a: 1 }} onChange={vi.fn()} />);
    fireEvent.change(input("a"), { target: { value: "5" } });
    rerender(<ParameterPanel cypher={TWO} params={{ a: 1, b: "y" }} onChange={vi.fn()} />);
    expect(input("a").value).toBe("5");
    expect(input("b").value).toBe("y");
  });

  it("calls the latest onChange", () => {
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = render(<ParameterPanel cypher={ONE} params={{}} onChange={first} />);
    rerender(<ParameterPanel cypher={ONE} params={{}} onChange={second} />);
    fireEvent.change(input("a"), { target: { value: "7" } });
    expect(second).toHaveBeenLastCalledWith({ a: 7 });
    expect(first).not.toHaveBeenCalled();
  });
});
