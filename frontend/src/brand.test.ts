import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const files = [
  "../docs/brand/fubala-logo-dark.svg",
  "../docs/brand/fubala-logo-light.svg",
  "../docs/brand/fubala-mark.svg",
  "public/favicon.svg",
];

describe.each(files)("brand svg %s", (file) => {
  const svg = readFileSync(resolve(__dirname, "..", file), "utf8");

  it("has no raster, external reference, font load or text element", () => {
    expect(svg).not.toContain("<image");
    expect(svg).not.toMatch(/url\((?!#)/);
    expect(svg).not.toMatch(/@import|@font-face/);
    expect(svg).not.toContain("<text");
    expect(svg).not.toMatch(/href\s*=\s*["']https?:/);
  });
});
