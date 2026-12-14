# Fubala brand

## Colours

Mark gradient, one diagonal `userSpaceOnUse` gradient from bottom left to top right, the same on dark and
light (the owner's flat reference sits on white): `#401788` (indigo), `#1B5CDF` (blue), `#0CAFE5` (cyan),
`#13F698` (green), at offsets 0, 0.32, 0.52 and 1 (fitted to the flat reference, axis at 45 degrees). Used in `fubala-mark.svg`, both logo files and the favicon.

Wordmark: `#DBE2EA` on dark, `#1B1F24` on light. One fill, no gradient.

## Font

The wordmark "Fubala" is set in Inter SemiBold (600), SIL Open Font License 1.1, converted to
`<path>` outlines, so no font is loaded at runtime. The licence is in `OFL.txt`.

## Files and where they are used

| File | Use |
| --- | --- |
| `fubala-logo-dark.svg` | README (dark `<picture>` source); copy in `frontend/src/assets/` for the sidebar (the UI is dark only) |
| `fubala-logo-light.svg` | README (light `<img>` fallback); ready for a future light theme |
| `fubala-mark.svg` | The mark alone |
| `frontend/public/favicon.svg` | Simplified mark, thicker stroke; linked in `frontend/index.html` |
| `frontend/public/favicon-32.png`, `apple-touch-icon.png` | 32x32 and 180x180 rasters of the favicon |

## How the outlines and PNGs were made

Outlines: download the Inter 4.0 release, take `extras/ttf/Inter-SemiBold.ttf`, and with
`uv run --with fonttools` draw the glyphs F, u, b, a, l, a through `SVGPathPen` (a `TransformPen`
flips y and scales to 64 px em), advancing by the `hmtx` widths. The result is the single `<path>`
in each logo file.

PNGs (from `frontend/public`):

```
npx --yes @resvg/resvg-js-cli --fit-width 32 favicon.svg favicon-32.png
npx --yes @resvg/resvg-js-cli --fit-width 180 favicon.svg apple-touch-icon.png
```

`mark-vs-reference.png` puts `logo-reference-flat.jpg` (left) next to `fubala-mark.svg` (right), rendered with
`npx --yes @resvg/resvg-js-cli` from a temporary SVG that places both images side by side.
