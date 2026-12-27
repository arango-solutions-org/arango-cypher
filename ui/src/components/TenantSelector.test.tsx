// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TenantRecord } from "../api/client";
import TenantSelector from "./TenantSelector";

afterEach(cleanup);

const TENANTS: TenantRecord[] = [
  { id: "Tenant/a", key: "a", name: "Acme", subdomain: "acme", hex_id: null },
  { id: "Tenant/b", key: "b", name: "Globex", subdomain: "globex", hex_id: null },
];

describe("TenantSelector", () => {
  it("starts each opening with an empty search", () => {
    render(<TenantSelector tenants={TENANTS} loading={false} selection={null} onSelect={vi.fn()} />);
    const pill = screen.getByRole("button", { name: /tenant/i });

    fireEvent.click(pill);
    fireEvent.change(screen.getByPlaceholderText("Search 2 tenants…"), { target: { value: "acme" } });
    expect(screen.queryByText("Globex")).toBeNull();

    fireEvent.click(pill);
    fireEvent.click(pill);
    expect((screen.getByPlaceholderText("Search 2 tenants…") as HTMLInputElement).value).toBe("");
    expect(screen.getByText("Globex")).toBeTruthy();
  });
});
