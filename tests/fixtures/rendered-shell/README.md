# Issue 107 rendered snapshots

These reduced fragments come from the first Patchright snapshot after the load
settle step on 2026-12-21. The fixtures keep the original content structure and
remove scripts, styles, site chrome, personal data and tracking attributes.
The regression tests restore each original snapshot's HTML character count
with inert style markup. The reduced model selector and Lexus UK snapshots
exercise the partial fallback even after the retry finds their main content.

- `partsouq.html` contains the vehicle group summary and its one linked diagram.
  The rendered group page has the diagram code 8601. The parts table lives on
  the linked diagram page.
- `choose.html` contains the model grid labels from
  `https://lexuspartsdirect.co.uk/choose-model/`.
- `ct.html` contains the model range, introduction and merchandise cards from
  `https://lexuspartsdirect.co.uk/lexus-ct/`.
- `lexus.html` contains the heading, introduction and part information sections
  from `https://www.lexus.co.uk/owners/parts-and-accessories/lexus-genuine-parts.`.
