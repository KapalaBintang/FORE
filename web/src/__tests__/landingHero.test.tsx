import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { LandingHero } from "../components/LandingHero";

describe("LandingHero and PrometheusTorch", () => {
  it("renders editorial headline, #E8651A torch SVG, CTAs, and factual footer strip", async () => {
    const user = userEvent.setup();
    const onStartCheck = vi.fn();

    const { container } = render(
      <MemoryRouter>
        <LandingHero onStartCheck={onStartCheck} galleryCount={16} />
      </MemoryRouter>,
    );

    expect(
      screen.getByRole("heading", { name: /See what breaks\s+before you upgrade\s*\./i }),
    ).toBeInTheDocument();

    const torchSvg = screen.getByRole("img", { name: /Prometheus torch with #E8651A flame/i });
    expect(torchSvg).toBeInTheDocument();
    expect(container.innerHTML).toContain("#E8651A");

    expect(screen.getByText(/16 precomputed gallery reports/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Browse gallery/i })).toHaveAttribute(
      "href",
      "/gallery",
    );

    await user.click(screen.getByRole("button", { name: /Check a package/i }));
    expect(onStartCheck).toHaveBeenCalledTimes(1);
  });
});
