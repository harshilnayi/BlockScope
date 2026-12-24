# BlockScope frontend

React single-page application built with Vite and Tailwind CSS. It sends
contracts to the backend's `/api/v1/scan` endpoint and shows the findings.
It does not send an API key, so scans made here are stored without an owner
(see the main [README](../README.md)).

```bash
npm ci --legacy-peer-deps
npm run dev          # development server on http://localhost:5173
npm run lint         # ESLint
npx vitest run       # unit tests
npm run build        # production bundle in dist/
```

In development the backend is expected at `http://localhost:8000/api/v1`.
Set `VITE_API_BASE_URL` to use a different address (see `.env.example`).
