import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { SafeMarkdown, sanitizeExternalHref } from "../components/SafeMarkdown";

describe("SafeMarkdown rendering safety", () => {
  it("strips raw HTML, script tags, iframes, and event-handler img tags", () => {
    const malicious = [
      'Normal text <script>window.__xss = 1;</script>',
      '<img src="https://evil.example/x.png" onerror="alert(1)" />',
      '<iframe src="https://evil.example/frame"></iframe>',
    ].join("\n\n");

    const { container } = render(<SafeMarkdown content={malicious} />);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });

  it("blocks remote markdown images without rendering img elements", () => {
    const md = "Check ![tracking pixel](https://evil.example/pixel.png) here.";
    const { container } = render(<SafeMarkdown content={md} />);
    expect(container.querySelector("img")).toBeNull();
  });

  it("blocks javascript: and data: links while enforcing rel=noopener noreferrer on https links", () => {
    const md = [
      "[bad js](javascript:alert(1))",
      "[bad data](data:text/html,<script>alert(1)</script>)",
      "[release notes](https://github.com/encode/httpx/releases/tag/0.28.0)",
    ].join(" ");

    const { container } = render(<SafeMarkdown content={md} />);
    const links = container.querySelectorAll("a");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute(
      "href",
      "https://github.com/encode/httpx/releases/tag/0.28.0",
    );
    expect(links[0]).toHaveAttribute("rel", "noopener noreferrer");
    expect(links[0]).toHaveAttribute("target", "_blank");
    expect(screen.getByText("bad js").closest("a")).toBeNull();
    expect(screen.getByText("bad data").closest("a")).toBeNull();
  });

  it("validates external href schemes strictly", () => {
    expect(sanitizeExternalHref("https://pypi.org/project/httpx/")).toBe(
      "https://pypi.org/project/httpx/",
    );
    expect(sanitizeExternalHref("javascript:alert(1)")).toBeNull();
    expect(sanitizeExternalHref("data:image/svg+xml;base64,PHN2Zz4=")).toBeNull();
    expect(sanitizeExternalHref("")).toBeNull();
  });
});
