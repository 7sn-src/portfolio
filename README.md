# portfolio

Hassan Alsanadi's personal portfolio, published at
[7sn-src.github.io/portfolio](https://7sn-src.github.io/portfolio/).

It's a static site with no dependencies. All the content lives in `data/*.json`,
and `build.mjs` turns it into plain HTML, CSS and a little JavaScript in `dist/`.

## Editing the content

| File | What it holds |
| --- | --- |
| `data/site.json` | Name, tagline, intro, web address, contact links, CV and photo |
| `data/about.json` | The About section |
| `data/achievements.json` | Awards, competitions and other achievements |
| `data/certificates.json` | Certificates, earned or in progress |
| `data/projects.json` | Projects (copy `_template` into `items`) |
| `data/experience.json` | Roles, clubs and volunteering (copy `_template` into `items`) |
| `data/education.json` | Schools and courses |
| `data/skills.json` | Skills, grouped |

A few things to know:

- A section with nothing in it is hidden, so empty files are fine.
- Text written as `[[ like this ]]` is a placeholder. It shows on the page with a
  dashed underline, and `npm run check` fails until it's replaced.
- Entries marked `"example": true` are format samples. They only appear with
  `npm run examples`.
- Pictures and documents go in `assets/`, and the CV goes in `cv/cv.pdf`. The CV
  section and buttons appear once that file exists.
- Everything in `data/` is published. Don't add a home address, phone number or ID.

## Running it locally

You need Node 18 or newer.

```sh
npm run dev       # build, then preview at http://localhost:4173
npm run examples  # the same, with the example entries shown
npm run check     # build and fail if a placeholder or problem is left
```

## Publishing

Every push to `main` builds the site and publishes it to GitHub Pages
(`.github/workflows/pages.yml`). Pull requests run `npm run check` first
(`.github/workflows/check.yml`), which publishes nothing.
