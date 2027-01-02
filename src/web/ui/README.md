# smite.diemer.codes UI

Vite + React. `npm run build` writes `dist/`, which `src/web/serve.py` serves.
The game is at `/` and the pipeline status pages are under `/status`.

## Why `index.html`'s head looks the way it does

These notes used to be HTML comments in `index.html`. Vite copies that file
verbatim, so every visitor downloaded them.

- **Icons.** There's one SVG favicon (`public/icon.svg`), used directly. It
  works everywhere that matters, and one file beats a pile of PNGs at four
  sizes. iOS won't take an SVG, so `/icon-180.png` is the one raster touch
  icon.
- **Manifest.** Android needs `manifest.webmanifest`, not just the touch icon.
  Without one, "Add to home screen" has no name and no artwork and falls back
  to cropping a screenshot. The 192 and 512 icons it names are rendered by
  `serve.py` from the same polygon as `/icon-180.png`, plus a maskable 512
  drawn inside Android's 80% safe circle. The motion lines run close enough to
  the edge that the uncropped artwork would lose its outermost blue and
  magenta strokes. The manifest is a static file in `public/`, which Vite
  copies to `dist/` unchanged, rather than another route: it never changes,
  and neither do the files it names.
- **Preview card.** `/og.png` is drawn by `serve.py` (`og.py`) on first request
  and kept in memory. It previews the game, so it says nothing that changes
  from day to day.
