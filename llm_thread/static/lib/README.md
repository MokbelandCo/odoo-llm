# Packaged browser libraries

Loaded on demand from this server only; nothing is fetched from a CDN.

| Library | Version | License | Source | Changes |
|---|---|---|---|---|
| KaTeX | 0.19.1 | MIT (`katex/LICENSE`) | npm `katex` `dist/` | woff2 fonts only; the `woff`/`ttf` fallbacks were removed from `katex.min.css` |
| highlight.js | 11.13.0 | BSD-3-Clause (`highlightjs/LICENSE`) | npm `@highlightjs/cdn-assets` `highlight.min.js` (common languages) | none |

Mermaid is not packaged here. `mh_knowledgebase` owns the only copy and
registers its renderer (see `docs/MARKDOWN.md`).
