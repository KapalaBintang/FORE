import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { LandingHero } from "../components/LandingHero";

describe("LandingHero and PrometheusTorch", () => {
  it("renders editorial headline, Prometheus holding #E8651A torch, CTAs, and factual footer strip", async () => {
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

    const prometheusImg = screen.getByRole("img", {
      name: /Prometheus holding a flaming #E8651A torch/i,
    });
    expect(prometheusImg).toBeInTheDocument();
    expect(prometheusImg).toHaveAttribute("src", "/prometheus.jpg");
    expect(prometheusImg).toHaveAttribute("width", "1341");
    expect(prometheusImg).toHaveAttribute("height", "2000");
    expect(container.innerHTML).toContain("#E8651A");
    expect(screen.getByText(/AST SIGNAL DIFF/i)).toBeInTheDocument();
    expect(screen.getByText(/COVERAGE GATE/i)).toBeInTheDocument();

    expect(screen.getByText(/16 precomputed gallery reports/i)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Browse gallery/i })).toHaveAttribute(
      "href",
      "/gallery",
    );

    await user.click(screen.getByRole("button", { name: /Check a package/i }));
    expect(onStartCheck).toHaveBeenCalledTimes(1);
  });
});
