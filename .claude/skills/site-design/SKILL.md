---
name: site-design
description: Reviews the start page, user guide and "What's new" (site/) by eye. Use for any change to site/, docs/site.yaml or webpages.py, and for any request to restyle them or "make it look less AI".
---

# Site design review

A flag below is a reason to look, not a verdict. Swapping one fashionable default for another isn't a fix.
Adapted from the site-design skill of [my-blog](https://github.com/jtouley/my-blog).

## Our rules

- The colours of the README pictures (`tools/readme_svg/gen.py`), light and dark. Colour means something: the
  button, links and the data.
- No outside fonts, files or scripts, and no JavaScript.
- Plain words a colleague would use, American spelling.
- Every figure has its source and the date it was read, and comes from a real answer of the live tool.
- Nothing that makes a doctor doubt the tool. Facts about the data (early figures, hidden counts, gaps) stay.
- No real patient or clinician's case.

## Steps

1. Change `docs/site.yaml` or `webpages.py`, then `make docs`. `site/style.css` is edited by hand.
2. Run the check: `cd tools/site_check && npm ci --ignore-scripts && node axe.mjs`.
3. Open every image in `tools/site_check/screenshots/`. A passing check says nothing about the look.
4. Judge each tell you see: a default or a choice, and why?
5. Answer what code can't:
   - If you deleted this visual, would the reader lose a fact?
   - Does the accent color mean something everywhere it appears?
   - Do two blocks look alike?
   - Would this copy fit any other product's page?

## The tells

| Tell | Source |
|---|---|
| Cream paper, serif, rust or terracotta accent | [1], [3], [4] |
| Near-black for black; one bright accent on dark | [1] |
| Hairline rules everywhere | [1] |
| All-caps label above a heading | [1], [2], [3], [5] |
| Middle dots joining meta; arrows on links | [1] |
| Identical rounded cards with soft shadows | [1], [5] |
| Cards with a colored edge | [2], [5] |
| Gradients | [1], [5], [6] |
| One word of a headline set apart | [1], [5] |
| 01, 02, 03 on things that aren't a sequence | [1], [5] |
| Fade and slide on entry, lift on hover | [1] |
| Emoji in headings | [6] |
| Mono for small labels | [1], [2] |
| Big number over a small label | [1] |

One pattern alone proves nothing, and [5] puts its own false positives at 5 to 10%.

[1]: https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md
[2]: https://simonwillison.net/2026/dec/7/llm-ui-smells
[3]: https://kylechayka.substack.com/p/the-generic-style-of-ai-web-design
[4]: https://news.ycombinator.com/item?id=50585720
[5]: https://www.adriankrebs.ch/blog/design-slop/
[6]: https://gist.github.com/birep/bb865b2799d3f86d55fde62d7911afbb
