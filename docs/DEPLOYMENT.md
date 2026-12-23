# Free-tier deployment: Vercel + Render + Neon

The repo contains a Next.js frontend and a FastAPI API with a background PDF-extraction worker.
Deploy the frontend on Vercel and the backend on Render, with PostgreSQL on Neon. The free-tier
Render blueprint stores uploaded PDFs and cropped figures in a private Neon S3-compatible bucket,
keeping PostgreSQL for structured data and avoiding the ephemeral filesystem. Local development continues using disk storage by default.

## 1. Database

Create a free Neon project in a region near the Render service (the blueprint uses Ohio).
Copy the PostgreSQL connection string from Neon into Render as DATABASE_URL. Never commit it.
Enable Object Storage in the Neon project and create a **private** bucket named
`examforge-assets`. Create a scoped credential for storage read/write access and copy
the branch S3 endpoint, access key and secret access key to Render. Do not commit them.
Neon Free has separate PostgreSQL and object storage quotas; monitor both as well as egress.
The object storage endpoint uses path-style S3 addressing.
The public figure route serves only cropped PNGs, not the source PDFs.

## 2. Backend

In Render, choose New > Blueprint and select this repository and main branch. The root render.yaml
uses free compute, one worker, private S3-compatible object storage, and a 25 MB per-PDF limit to reduce
memory pressure. Enter the following values in Render's secure environment fields:

| Variable | Value |
|---|---|
| DATABASE_URL | Neon connection string |
| S3_ENDPOINT_URL | Neon branch S3 endpoint |
| S3_ACCESS_KEY_ID | Scoped storage access key |
| S3_SECRET_ACCESS_KEY | Scoped storage secret |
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
- Uploaded PDFs and cropped figures persist in private object storage; transient extraction cache files do not.
- Object storage has a separate 5 GB free limit; PostgreSQL has 1 GB. Public egress is shared (5 GB/month per project). Review all usage regularly.
- The free setup is intended for personal and portfolio use, not guaranteed uptime or high traffic.
- Gemini free-tier quotas apply independently; the configured models must be available to the key.
- Interrupted extraction jobs follow the existing worker's stale-job recovery policy.
- Use paid hosting or larger object storage for larger workloads and predictable availability.
