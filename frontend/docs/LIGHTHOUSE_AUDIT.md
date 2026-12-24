# Lighthouse report

`lighthouse-report.report.html` and `lighthouse-report.report.json` in this
directory are the output of one Lighthouse run. What the JSON file records:

- Lighthouse 13.1.0, run from the command line on 2026-04-28.
- Target: `http://localhost:5173/`, the Vite development server
  (`npm run dev`). It was not run against a production build.
- Settings: mobile emulation (412 x 823 screen) with simulated network and
  CPU throttling.
- Category scores: performance 95, accessibility 100, best practices 100,
  SEO 91.

The scores describe that single run on the machine it was run on. The
frontend source has changed since, and no workflow repeats the run, so they
are a record of that day and not a statement about the current code.
