# Free-tier deployment: Vercel + Render + Neon

The repo contains a Next.js frontend and a FastAPI API with a background PDF-extraction worker.
Deploy the frontend on Vercel and the backend on Render, with PostgreSQL on Neon. The free-tier
Render blueprint stores uploaded PDFs and cropped figures in the database instead of an ephemeral
filesystem. Local development continues using disk storage by default.

## 1. Database

Create a free Neon project in a region near the Render service (the blueprint uses Ohio).
Copy the PostgreSQL connection string from Neon into Render as DATABASE_URL. Never commit it.
Neon Free storage and compute quotas are limited; monitor usage and remove unwanted documents.
The public figure route serves only cropped PNGs, not the source PDFs.

## 2. Backend

In Render, choose New > Blueprint and select this repository and main branch. The root render.yaml
uses free compute, one worker, database-backed file storage, and a 25 MB per-PDF limit to reduce
memory pressure. Enter the following values in Render's secure environment fields:

| Variable | Value |
|---|---|
| DATABASE_URL | Neon connection string |
| GEMINI_API_KEY | Google AI Studio key |
| ADMIN_EMAIL | Your admin email |
| ADMIN_PASSWORD | A strong, unique admin password |
| CORS_ORIGINS | Your deployed Vercel origin (you can update it later) |

Render generates JWT_SECRET. Do not use default local-development credentials in production.

The health check at /api/health should return {"ok":true}. If no Gemini key is available,
set EXTRACTION_PROVIDER=heuristic for basic text-based extraction; scanned or complex papers
require the Gemini provider and sufficient quota.

## 3. Frontend

In Vercel, import this repository; select Next.js and set Root Directory to frontend.
Set NEXT_PUBLIC_API_URL to the Render service's HTTPS base URL (without a trailing slash).
Deploy and copy the resulting Vercel domain.

## 4. CORS and verification

Set CORS_ORIGINS in Render to the Vercel URL, for example https://example.vercel.app.
Redeploy Render, then test login, PDF upload, extraction, tests and analytics. The frontend
must be rebuilt when NEXT_PUBLIC_API_URL changes.

## Limits

- Render Free can sleep and has limited memory and monthly usage. A cold start can delay API calls.
- Uploaded PDFs and cropped figures persist in PostgreSQL; transient extraction cache files do not.
- The database free-tier storage limit includes the PDFs and images. Review database usage regularly.
- The free setup is intended for personal and portfolio use, not guaranteed uptime or high traffic.
- Gemini free-tier quotas apply independently; the configured models must be available to the key.
- Interrupted extraction jobs follow the existing worker's stale-job recovery policy.
- Use paid hosting or durable object storage for larger workloads and predictable availability.
