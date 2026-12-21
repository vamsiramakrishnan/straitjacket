# The front page of the documentation site

`site/public/index.html`, with `site/public/assets/` and `site/public/icons/`, is the home page of the documentation
site, served at `/straitjacket/`. It is a scroll-driven, pure procedural Three.js page inspired by Dieter Rams
(Vitsœ 606 Universal Shelving System, Braun SK 4 / T3, and Braun Atelier R4 / Ulm School drafting plates) that shows
how Straitjacket (`ctx-harness v1.10.0`) works. The documentation's own landing page is at `/straitjacket/docs/`
(`site/src/content/docs/docs.mdx`), and every other page stays at its address.

## Design & provenance

This page replaced the earlier Blender-generated `.glb` prototype (`22.8 MB`, of which `21.9 MB` were model textures)
with zero external 3D models (`0 B` `.glb`). All three instruments are built procedurally in Three.js (`r170`) with
`RoomEnvironment` studio lighting and a true `THREE.OrthographicCamera` elevation lens:

- **Vitsœ 606 Modular Containment Wall** (`src_site/scene/instruments/vitsoeAcpBus.js`): 3 satin-aluminum E-tracks,
  4 cantilevered bays (Bay 01 120-lamella raw log stack, Bay 02 slotted aperture comb, Bay 03 `531 tok` digest card
  with the vermilion `L14,238` pin, Bay 04 7-cartridge ACP harness bus + Task Ledger contact rail).
- **Braun SK 4 / T3 Containment Deck** (`src_site/scene/instruments/sk4ContainmentDeck.js`): enameled housing with
  shadow-gap seam, 99-hole `InstancedMesh` intake lattice, 4 linear aluminum gate switches, mechanical token lamella
  bay, bridge-mounted `L14,238` pointer, and hinged smoked acrylic dust cover.
- **Vitsœ-Mounted Atelier Vernier Anchor Caliper** (`src_site/scene/instruments/atelierVernierCaliper.js`): twin
  E-track wall mount, `L001`–`L140` silkscreened metrology beam, sliding Vernier magnifier carriage, and physical
  `REFUSED · STOP` mechanical latch for rewritten spans.

The visual direction was established through a `/dstack` divergence arena (`Proven` Braun SK 4 light, `Cross-Hybrid`
Braun Atelier graphite dark, and `Wildcard` Vitsœ 606 orthographic drafting wall) and implemented across four
orthogonal planes (`plane-materials`, `plane-instruments`, `plane-stage`, `plane-editorial`) using `gemini-4-hydrogen-high`
workers, gated by `pixel-audit`, WCAG 2.1 contrast checks, and deterministic `renderAt(t)` (`M50`) seek parity.

## What is where

```
site/home/src_site/
  index.html, styles.css, main.js           Ulm poster layout, light/dark Braun tokens, ARIA tabs, motion controls
  data/straitjacketData.js                  Receipt-verified numbers and verbatim field-needle digest fixture lines
  scene/materials.js                        Calibrated light (#F7F6F2) & dark (#1C1D1B) PBR materials + HiDPI silkscreens
  scene/Stage3D.js                          Orthographic Three.js studio stage + deterministic single-clock renderAt(t)
  scene/instruments/                        Procedural Vitsœ 606 wall, SK 4 deck, and Atelier Vernier caliper
site/home/vite.config.js, package.json, package-lock.json
site/public/index.html, assets/             Built bundle (three.js r170, Lenis, self-hosted latin JetBrains Mono)
site/public/icons/                          Harness icons loaded at run time
```

The docs build (`npm run build` in `site/`) does not build this page; it copies `site/public/` as it is.

## Rebuild it

```bash
cd site/home
mkdir -p public && cp -r ../public/icons public/
npm ci && npm run build                  # writes site/home/site/
cp site/index.html ../public/index.html
rm -f ../public/assets/* && cp site/assets/* ../public/assets/
```

## Alignment with `docs/VISUAL-DESIGN.md`

- **Receipts before spectacle:** Numbers come from `evals/field-needle-record.json`, `evals/anchor-drift-2026-08-20.json`,
  `evals/agentbench/deepswe-2026-09-13.md`, `evals/agentbench/results/pack_recall.json`, and `evals/agentbench/RESULTS.md`.
  The digest specimen renders verbatim lines from `tests/fixtures/field_needle_main_digest.txt`. Illustrative anchor
  diffs and ACP dry-run plans are explicitly labelled as illustrative.
- **No decorative glow or scrims:** Zero bloom, zero neon particles, zero gradient backdrops; semantic colour only.
- **Light & dark variants:** Default high-key Ulm drafting paper (`#F7F6F2`) with live Braun Atelier graphite
  (`#1C1D1B`) toggle updating both CSS tokens and Three.js studio materials atomically.
- **Self-hosted typography & accessibility:** System Neo-Grotesque sans plus self-hosted `@fontsource/jetbrains-mono`
  (latin subset only, zero external font requests), prominent `Documentation →` links in the masthead/hero/footer,
  skip link, keyboard-navigable WAI-ARIA tablists, `prefers-reduced-motion` handling, and a visible `Pause 3D` control.
