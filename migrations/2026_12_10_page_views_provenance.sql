-- Stage 0 request provenance on page_views (Charlie approved 2026-12-10).
--
-- PURPOSE: OBSERVATION ONLY. Measure how much traffic reaches the Render
-- origin without passing through OUR Cloudflare zone.
--
-- Why: measured 2026-12-10, https://xrpldashboard.onrender.com answers HTTP
-- 200 on /healthz, /check and /. The zone logged ~6.4k GETs for Dec 2-5
-- while route_status_log shows 55,363 /check GETs over Dec 2-4 alone, all
-- method GET (so a GET-only zone counter does not explain the gap).
-- page_views had no host or cf_ray column, so that ~49k deficit could not be
-- attributed per request. These three columns close that blind spot.
--
-- trusted_provenance is a HEURISTIC, NOT a security boundary. Host is
-- client-settable, so it measures traffic shape and authenticates nothing.
-- The real check is Stage 1's zone-injected secret header, which is
-- deliberately NOT approved yet -- the decision comes after a week of this
-- data.
--
-- Note cf_ray alone is insufficient: *.onrender.com sits behind Render's own
-- Cloudflare account and returns a cf-ray too, so the app requires BOTH a
-- cf_ray and one of our own hostnames before marking a row trusted.
--
-- SAFE TO APPLY WHILE THE SITE IS RUNNING. All three are additive and
-- nullable, and the writer names them only after a read-only probe proves
-- all three exist (db.page_views_has_provenance, cached, negative re-probed
-- every 10 minutes). So the deploy may precede or follow this migration in
-- either order, and a pending migration costs the three observation fields
-- rather than the pageview row.
--
-- Rollback is symmetric and equally safe:
--   ALTER TABLE page_views DROP COLUMN IF EXISTS trusted_provenance;
--   ALTER TABLE page_views DROP COLUMN IF EXISTS cf_ray;
--   ALTER TABLE page_views DROP COLUMN IF EXISTS host;
-- (the probe flips back to false within 10 minutes and the writer stops
-- naming them)

ALTER TABLE page_views ADD COLUMN IF NOT EXISTS host TEXT;
ALTER TABLE page_views ADD COLUMN IF NOT EXISTS cf_ray TEXT;
ALTER TABLE page_views ADD COLUMN IF NOT EXISTS trusted_provenance BOOLEAN;
