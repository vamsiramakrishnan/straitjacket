# The front page of the documentation site

The home page of the documentation site, served at `/straitjacket/`, is two hand-editable HTML files with no build step:

| File | Look |
|---|---|
| `site/public/index.html` | By day: one sheet of typewriter paper, struck so often that it tears |
| `site/public/night.html` | By night: a long exposure of a rushing log, in which the kept lines stay sharp |

Both tell the same thing and link to each other. `index.html` sends a reader to `night.html` when they chose dark, or
when their system is dark and they chose nothing. The choice is stored as `starlight-theme`, the name that Starlight uses
for the docs, so the home page and the docs always agree. The documentation's own landing page is at `/straitjacket/docs/`
(`site/src/content/docs/docs.mdx`), with the same two looks from `site/src/styles/docs.css` and `landing.css`.

## What is where

```
site/public/index.html, night.html   The two pages, each with its own styles and script
site/public/assets/log.js            The field-needle log, all 20,001 lines, packed. Both pages fetch lines from it
site/public/assets/*.webp            Pictures of paper and of light. docs-tear.webp is cutout.webp trimmed for the docs
site/public/assets/fonts/            Newsreader, Recursive and Familjen Grotesk (SIL Open Font License), self-hosted
```

`npm run build` in `site/` copies `site/public/` as it is. Links between the pages are relative, and links to the docs
start with `/straitjacket/`.

## When something changes

- **A new release:** both pages show the version, `v1.11.0` now.
- **A new measurement:** the numbers come from `evals/field-needle-record.json`, `evals/anchor-drift-2026-08-20.json` and
  the section "What the measurements show" of the repository's README. Change them in both pages.
- **The log:** `LOG.line(n)` returns the line with that number. The unpacked text has the SHA-256 that is recorded in
  `evals/field-needle-record.json`.

## Where the look comes from

The pages were chosen from drafts made with [dstack](https://github.com/vamsiramakrishnan/dstack). The pictures are
generated and show no real measurement; every line of text over them is real. The atmosphere of these pages is an
exception to `docs/VISUAL-DESIGN.md`, which still holds for every diagram. On paper, red marks links and what costs more
or gets lost.

## The page before this one

`src_site/`, `vite.config.js`, `package.json` and `site/public/icons/` are the source of the earlier Three.js page (Vitsœ
shelving and a Braun deck). Its built files are gone from `site/public/assets/`; To make them again in
`site/home/site/`, run in this folder:

```bash
mkdir -p public && cp -r ../public/icons public/
npm ci && npm run build
```
