# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Project

**Tunefry** — music distribution platform for indie artists. Artists create
releases, upload audio masters + cover art, submit for distribution to
DSPs/stores, manage subscriptions, and get analytics. This repo is the
**FastAPI backend**; the frontend is a separate React SPA at
`C:\Users\ViditVaibhav\Desktop\tunefry frontend\TUNEFRY-FRONTEND`.

## Working rules

**Never make or take business/product decisions. Ask first.** Pricing, limits and caps,
who gets what plan or access, referral/commission terms, what a user may or may not do,
and anything that changes what customers pay or receive belong to the owner. If a request
is ambiguous about any of these, or a technical fix would change them as a side effect,
stop and ask before writing code. Do not add a rule "to be safe", widen a request's scope,
or pick a default for a product question. State what is unclear and offer options; the
owner decides.

## Stack

| Layer | Technology |
|-------|-----------|
| API framework | FastAPI 0.115+ (async), Python 3.12 |
| Auth + DB | Supabase (GoTrue auth, PostgreSQL, JWKS) |
| File storage | Cloudflare R2 (S3-compatible via boto3) |
| Email | Resend (custom HTTP, replaces Supabase SMTP) |
| Payments | Razorpay (INR) |
| Frontend | React 18 + Vite SPA deployed on Vercel |
| Backend deploy | Render (Docker); prod API at `https://api.tunefry.com` (CNAME → `backend1-xzx5.onrender.com`, which still works directly) |

Cloudinary and Upstash are **not used** — R2 replaced Cloudinary; Upstash
was planned but never wired in.

## Run locally

```bash
.\venv\Scripts\activate          # Windows venv already created
pip install -r requirements.txt
cp .env.example .env             # fill in all secrets
uvicorn app.main:app --reload
```

- Swagger docs: `http://localhost:8000/docs`
- Health: `GET /health`

## Tests

`tests/` — stdlib `unittest` (no pytest dependency added). Everything runs
fully offline: the Supabase client is faked via `tests/fakes.py` (a minimal
fluent query-builder stand-in — `table().select().eq()...execute()` chains,
plus `auth.admin.get_user_by_id`), and FastAPI's `TestClient` (already
available via `fastapi`/`starlette`, no extra install) exercises endpoints
with `app.dependency_overrides` swapping in a fake `CurrentUser` for
`get_current_user`. There is **no live Supabase project or seeded test DB** —
these are logic-level unit/endpoint-contract tests, not full integration
tests against real Postgres. `FakeQuery.update()` merges the written fields
into whatever row(s) are already queued for that table, and `.upsert()` does
the same **only when called with a single dict** (single-row-per-key tables,
e.g. `blog_publish_credits`) — so a service function that reads `res.data`
right after writing (the `update(...).execute()` → `res.data[0]` pattern used
by `blog/service.py`'s `review_post`/`set_flags`, or `credits.py`'s
`consume_publish_credit`) sees the post-write row, not a stale snapshot.
A **list-input** `.upsert()` (bulk upserts, e.g. the Excel import's
`song_stats.upsert(rows_to_upsert, ...)`) is left as a no-op against `_data`
— only `last_upsert` is recorded — matching the pre-existing behavior that
`test_song_stats_import.py`'s balance assertions already depend on (the fake
upsert must not feed back into a later `recompute_balance()` read of the same
table). `.insert()` still just records `last_insert` without mutating
`_data`. `.range(start, end)` is the one exception: it's honoured as a one-shot slice
on the next `execute()` (without mutating `_data`), so `.range()` paging loops
terminate and page-boundary bugs are testable.
`.is_()` (e.g. `.is_("recipient_email", "null")`) is a no-op
passthrough like `.eq()`/`.limit()`/`.order()` — same "the fake doesn't
actually filter, tests must pre-supply the exact rows a real Postgrest query
would return" rule that already applies to every other filter method.

```bash
.\venv\Scripts\activate
python -m unittest discover -s tests -v
```

### Release quota, referral %, email change (Dec 2026)

- A Single Song plan covers one release. The first release marks the subscription
  `expired` (`billing.service.mark_consumed`), so the user is Free from then on.
- **Free is capped at 10 releases** (owner's decision 2026-12-27, replacing the
  2026-12-20 "no cap"). `submissions/limits.py` counts every non-declined release the
  account has ever made (old-site ones included) and 403s `release_quota_exceeded`
  before the upload is parsed; it fails closed (503). Applies to the *effective* plan, so
  lapsed paid / used Single Song users are held to it. Paid plans are never counted.
  `/billing/me` returns `releases_used`, `releases_remaining` (null on paid),
  `release_locked`. `tests/test_release_quota.py`; tests that post to `/submissions/*`
  must patch `sub_router.assert_release_quota` or the DB.
  Each submission is tagged with the plan the user has *now* (`submissions/router.py`
  `_live_user`), not the possibly-stale JWT plan. Paid plans last 365 days
  (`assign_plan`); after that `effective_plan` / the JWT hook / the 6-hourly reaper in
  `main.py` treat the user as Free. `tests/test_subscription_lifecycle.py`.
- `referrals/settings.py` holds the admin-editable commission % (migration
  `0020_referral_settings.sql`, falls back to 10%). Tests that call `credit_referral` patch
  `referral_settings.commission_rate` so they stay offline.
- **Withdrawn is derived, not counted (2026-12-29, migration `0022_withdrawn_baseline.sql`)**:
  `total_withdrawn = artist_balances.withdrawn_baseline + Σ(paid withdrawal_requests)`, worked
  out by `earnings.service.compute_balance()` on every recompute. `withdrawn_baseline IS NULL`
  (or column missing) = keep using the stored total, which `add_to_total_withdrawn()` maintains.
  Deleting a *paid* request must go through `keep_paid_amount_withdrawn()` first. Ledger reads
  raise on any error except a missing table, so a DB blip never saves a wrong balance.
  Why: payouts marked paid on 2026-12-16, before the 12-08 fix was pushed, were never counted
  (repaired by `migration/repair_paid_withdrawals_20261229.py`). A commit is not a deploy.
- **Excel import is preview-then-save (2026-12-29)**: `POST /admin/song-stats/import` with
  `preview=true` writes nothing and returns new / changed / same rows, balance before → after and a
  `fingerprint`; sending that back with the save applies exactly what was shown (409 if data or
  rate moved). Identical rows are never rewritten; titles reuse the saved spelling (the unique
  key is case-sensitive); saved rows missing from the file are reported, never deleted, because
  one month is often spread over several files. Owner's rule: different amounts are shown, then
  **replaced**, never added. Logic: `admin/stats_import.py` (pure); UI: `ImportPreview.jsx`.
- `admin/email_migration.py` renames a user's email across every email-keyed table with
  rollback; add any new email-keyed table to `SIMPLE_TABLES`/`KEYED_TABLES` there.
- `.env` points at the real Supabase project: a test that reaches an unpatched
  `get_service_client()` reads production. Patch the data source, don't rely on errors.

Currently covers the Refer & Earn feature end-to-end at the logic level:
referral-code generation/resolution, `credit_referral`'s 10% commission math
and its no-op paths (no referral, free plan, missing referrer email, DB
errors always swallowed — never raised into the caller), `recompute_balance`
folding `referral_earnings` into the existing wallet (including graceful
degradation when migration 0010 hasn't been applied yet), the
`GET /referrals/me` contract, and the `SignUpRequest.referral_code` optional
field. When adding a new module, prefer extending `tests/fakes.py` over
mocking `get_service_client` ad hoc in each test file.

## Backend structure

```
app/
  main.py                     # FastAPI factory, CORS, / and /health
  core/
    config.py                 # pydantic-settings; all env vars; computed bool flags
    supabase_client.py        # anon / service-role / PKCE client factories
    security.py               # JWKS ES256 JWT verification (decode_token)
    email.py                  # Resend HTTP API; confirmation + reset HTML templates
    r2_client.py              # boto3 R2 client; presign_put/presign_get; key builder; get_object/head_object
    spotify.py                # open.spotify.com og-tag metadata (no API key) + Spotify CDN image download
  modules/
    auth/
      router.py               # /auth/* — signup, login, logout, confirm, OAuth, reset
      dependencies.py         # get_current_user (cookie or Bearer, auto-refresh)
      cookies.py              # httpOnly session + PKCE cookie helpers
      schemas.py              # SignUpRequest, LoginRequest, etc.
    billing/
      plans.py                # Plan/Feature enums, PLAN_SPECS dict, entitlement matrix
      service.py              # subscriptions table R/W (service-role); effective_plan
      dependencies.py         # require_feature(...) FastAPI route guard
      payment.py              # Razorpay order creation + HMAC-SHA256 verify
      pricing.py              # live prices: DB list price + scheduled offer events (60s cache, never raises)
      router.py               # /billing/* endpoints
      schemas.py              # PlanSummary, MyPlanResponse, order/verify DTOs
    profile/
      service.py              # get_profile / upsert_profile via service-role client
      router.py               # GET|PUT /profile/me
      schemas.py              # ProfileResponse (is_complete, missing_fields)
    home/
      service.py              # get/upsert home_content table (CMS, id=1 singleton)
      router.py               # GET /home/content (public); GET /home/assets/{key}
      schemas.py              # HomeContent, ArtistCard, YTTestimonial
    media/
      router.py               # POST /media/presign → R2 presigned PUT URL
    submissions/
      router.py               # POST /submissions/{type}; GET /submissions/my
    earnings/
      router.py               # /earnings/* + /withdrawals (artist earnings + payouts)
      service.py              # song_stats/artist_balances reads; create_withdrawal (zeroes balance)
      schemas.py              # WithdrawalRequestBody
    referrals/
      service.py              # referral_code gen, resolve_referrer, credit_referral (10% commission)
      router.py               # GET /referrals/me
    blog/
      router.py               # /blog/* — categories, credits, submit, mine, posts, assets
      service.py              # slugify, row↔response mapping, create/list/review query helpers
      credits.py              # blog_publish_credits ledger (free-article + paid packs)
      payment.py              # Razorpay order/verify for credit packs (separate from billing/payment.py)
      ai.py                   # OpenAI rewrite_article(title, body) — admin-triggered only
      schemas.py               # CreditStatus, PostSummary/PostDetail, AdminPost, etc.
    notifications/
      router.py               # GET /notifications/announcements — merges broadcasts + personal rows
    reviews/
      router.py               # public /reviews, /reviews/{slug}, /reviews/media/{key} (Range-aware R2 stream)
      admin.py                # /admin/reviews/* (X-Admin-Secret) — CRUD, Spotify lookup, video upload, order
      service.py              # SEO slugs, publish rules, media_url(), artist_reviews queries
      schemas.py              # ReviewOut (public), AdminReviewOut, create/update DTOs
    admin/
      router.py               # /admin/* (X-Admin-Secret header required) — includes /admin/blog/*
templates/
  confirm.html                # email-confirmation result page (Jinja2)
  reset_password.html         # set-new-password form (Jinja2)
supabase/
  migrations/                 # SQL run once manually in Supabase SQL editor
```

## Frontend structure (separate repo)

Path: `C:\Users\ViditVaibhav\Desktop\tunefry frontend\TUNEFRY-FRONTEND`
(note the nested `TUNEFRY-FRONTEND` folder — it holds `index.html`, `src/`, `package.json`, and its own `.git`)
GitHub: https://github.com/tunefry-dotcom/TUNEFRY-FRONTEND.git (backend: https://github.com/tunefry-dotcom/backend1.git)

**Google Analytics 4 (`G-LJLRGNJHSP`)** — added as a second `gtag('config', ...)`
line in the same `index.html` snippet (no second `<script src>`). SPA route
changes are auto-tracked by GA4 Enhanced measurement. Custom events
(`sign_up`, `purchase`) are not wired yet.

**Google Ads tag (gtag.js, ID `AW-18507080031`)** — pasted verbatim into the
`<head>` of `index.html` (right after `<meta charset>`), NOT in React code. The
SPA has a single HTML shell, so it loads exactly once on every route. There is
no CSP in `index.html`/`vercel.json`, so nothing else needs allow-listing. Do
not add a second copy in a component or it will double-count. Ships to prod
only after a Vercel redeploy. EEA consent mode is not set up (not needed for
the India audience; Google's console prompts about it optionally).

```
src/
  context/AuthContext.jsx     # global user state; fetches /auth/me + /billing/me in parallel
  lib/
    auth.js                   # login, signup(..., referralCode), logout, getCurrentUser
    billing.js                # FEATURES enum, canAccess(), fetchPlans(), changePlan()
    payment.js                # Razorpay order + verify flow; ProfileIncompleteError
    profile.js                # getProfile(), updateProfile()
    referrals.js              # getMyReferrals() -> GET /referrals/me
    r2upload.js               # validates file type/dimensions; calls /api/upload/r2
    blog.js                   # Tunefry Daily: getCategories/getPosts/getPostBySlug/
                               #   getRelatedPosts/getMyPosts/uploadBlogImage/submitArticle/
                               #   getCreditStatus/createCreditOrder/verifyCreditPayment/
                               #   buyCreditPack (Razorpay checkout, same pattern as payment.js)
  components/
    ProtectedRoute.jsx        # spinner while loading; redirects unauthenticated
    PlanGate.jsx              # blocks feature if not confirmed or wrong plan
    AppLayout.jsx             # sidebar + topbar + optional right panel
    PublicLayout.jsx          # nav + footer for marketing pages
  pages/                      # one file per route (98 .jsx files total)
  data/plans.jsx              # hardcoded plan catalogue (pricing page)
  styles/                     # component-scoped CSS (custom, no UI library)
```

**Frontend → backend:** all calls use `credentials: 'include'` (cookies). The
API base URL is centralized in `src/lib/config.js` as `API_BASE` — read from the
`VITE_API_BASE` env var (prod = `https://api.tunefry.com`), falling back to
`https://backend1-xzx5.onrender.com` when the env var is unset.
Do not hardcode the backend URL in new files; import `API_BASE` from
`src/lib/config.js` instead.

**Safari/incognito login — FIXED (2026-08-11) via shared parent domain.** The
frontend (`tunefry.com`/`www`, Vercel) and backend are now on the same
registrable domain: backend served at `api.tunefry.com` (Render custom domain,
CNAME → `backend1-xzx5.onrender.com`). Session cookies are scoped
`Domain=.tunefry.com` (first-party for both apps), so iOS Safari ITP / incognito
no longer block them. Production config: Render `COOKIE_DOMAIN=.tunefry.com`,
`COOKIE_SAMESITE=none`, `COOKIE_SECURE=true`, `FRONTEND_URL=https://tunefry.com`,
`EXTRA_CORS_ORIGIN=https://www.tunefry.com`,
`OAUTH_CALLBACK_BASE_URL=https://api.tunefry.com`; Vercel
`VITE_API_BASE=https://api.tunefry.com` (Vite inlines at build → redeploy needed
to change); Supabase redirect allowlist includes `tunefry.com` + `api.tunefry.com`.
**Gotcha:** `VITE_API_BASE` points at a domain that must actually resolve — if
`api.tunefry.com` DNS/cert is missing, the whole site goes down in *every*
browser (not just Safari). Full write-up in `docs/auth-crosssite-cookie-fix.md`.

**Auth state machine:**
- `user === undefined` → loading (shows splash)
- `user === null` → logged out
- `user === { id, email, plan, planName, entitlements, isFree, planConfirmed, ... }` → logged in

**LocalStorage keys (per user-id):**
- `tf_plan_chosen_{uid}` — user has selected a plan (hides "choose first" gate)
- `tf_pitched_{uid}` — JSON array of submission IDs already dismissed from pitch UI
- `tf_notif_ts_{uid}` — timestamp of last approval notification check
- `tunefry_admin_secret` — sessionStorage key for admin panel secret

**Playlist pitching eligibility window (2026-09-15)** — a submission is only
pitchable (shown in Overview's "Pitch Your Song" card and the `/pitch-song`
song dropdown) when `isPitchEligible()` (`src/lib/pitchEligibility.js`)
returns true: `status === 'approved'`, `submission_type` is `new_song` or
`new_album` (transfers excluded — those releases are already live
elsewhere), `today − created_at ≥ 30 days` (must sit in the system for 30
days before it activates), and `today < data.go_live_date` (turns off the
day the release goes live). Computed entirely client-side in `Overview.jsx`
and `PitchSong.jsx` — no backend change, since `GET /submissions/my`
already returns `created_at` and `data.go_live_date` verbatim.

## Auth model

- **Session transport = httpOnly cookies** (`sb-access-token`, `sb-refresh-token`)
  set by FastAPI; Bearer header accepted as fallback for API clients.
- **Token verification = JWKS / ES256** done locally in `core/security.py` via
  `PyJWKClient` against `{SUPABASE_URL}/auth/v1/.well-known/jwks.json`
  (10-min JWKS cache; auto-refreshes on unknown `kid`). HS256 fallback only if
  `SUPABASE_JWT_SECRET` is set (legacy projects).
- **Signup does NOT use `auth.sign_up`.** Supabase's built-in SMTP hangs 30s+
  on this project. Instead: (1) `admin.create_user` (no email) → (2)
  `admin.generate_link(type="signup")` → (3) send via **Resend HTTP API**
  (`core/email.py`, async httpx). Duplicate emails detected via
  `_is_duplicate_email_error` — checks the SDK's structured
  `AuthApiError.code` first (`email_exists`/`user_already_exists`/
  `identity_already_exists`), falling back to substring matching on the
  error message only for exceptions without a `.code`. Rolls back user if
  email send fails.
- **Password complexity** — self-serve `SignUpRequest.password` and
  `ResetPasswordRequest.password` (`app/modules/auth/schemas.py`) both require
  ≥8 chars + at least one uppercase + at least one lowercase letter
  (`_validate_password_complexity`), 422 otherwise. Scoped to these two
  schemas only — admin-driven password paths in `app/modules/admin/router.py`
  (`admin_create_user`, `set_user_password`) deliberately stay at the old
  6-char minimum with no complexity rule.
- **Email confirmation** — `token_hash` query-param flow. Link points to
  `{OAUTH_CALLBACK_BASE_URL}/auth/confirm?token_hash=…&type=email`; server
  verifies with `auth.verify_otp(...)`. OTP type must be `"email"` (not
  `"signup"` — that's deprecated).
- **Password reset** — same Resend flow; token minted via
  `admin.generate_link(type="recovery")`. `forgot_password()` deliberately
  carves out one exception to the usual swallow-everything anti-enumeration
  pattern: `AuthApiError.code == "user_not_found"` → 404 "No account found
  with this email address." (confirmed account existence by request). Every
  other failure (Resend errors, rate limits, any other Supabase error) still
  swallows into the generic 202. `except AuthApiError` is ordered before the
  generic `except Exception` — reversing that order would silently eat the
  404 case too, since `AuthApiError` is itself an `Exception` subclass.
- Supabase GoTrue client timeout raised to `SUPABASE_HTTP_TIMEOUT` (30s) in
  `_apply_timeout`; sync SDK calls run via `run_in_threadpool`.
- **Google OAuth** uses PKCE with stateless code-verifier storage: serialized
  to/from a short-lived (10 min) cookie, no server session needed.

## All endpoints

### Auth
| Method | Path | Notes |
|--------|------|-------|
| POST | `/auth/signup` | Creates unconfirmed user + sends Resend email |
| POST | `/auth/login` | Sets httpOnly session cookies |
| POST | `/auth/logout` | Clears cookies + invalidates Supabase session |
| GET | `/auth/me` | Protected — returns CurrentUser |
| GET | `/auth/confirm` | Email confirmation callback; sets session |
| POST | `/auth/forgot-password` | Sends reset email via Resend. 202 normally; 404 if the account doesn't exist (`AuthApiError.code == "user_not_found"`) — all other failures still swallow into 202 |
| GET | `/auth/reset-password` | Renders reset form in a temp recovery session |
| POST | `/auth/reset-password` | Updates password, clears recovery cookies |
| GET | `/auth/google/login` | Redirects to Google consent (PKCE) |
| GET | `/auth/google/callback` | Exchanges code, sets session, redirects frontend |
| POST | `/auth/dev/create-user` | Pre-confirmed user; gated by `DEV_AUTH_ENABLED` |

### Billing
| Method | Path | Notes |
|--------|------|-------|
| GET | `/billing/plans` | Public plan catalogue |
| GET | `/billing/me` | Protected — plan + entitlements + lifecycle |
| POST | `/billing/select-free` | Explicitly activate Free plan + set plan_confirmed |
| POST | `/billing/orders` | Protected — creates Razorpay order (amount server-derived) |
| POST | `/billing/verify-payment` | Verifies HMAC-SHA256, grants plan, refreshes session |
| POST | `/billing/change-plan` | Dev-only; gated by `DEV_AUTH_ENABLED` |

### Profile
| Method | Path | Notes |
|--------|------|-------|
| GET | `/profile/me` | Protected — profile row + is_complete + missing_fields |
| PUT | `/profile/me` | Protected — partial upsert via service-role. `full_name`, `artist_name`, `phone` are in `EDITABLE_FIELDS` and always accepted. On the frontend (`Profile.jsx`) these inputs are `disabled` unless the user has `CUSTOM_LABEL` feature (Double Artist / Label plan); Spotify and Apple Music URLs follow the same gate and additionally lock permanently after first save on lower plans. |

### Home (CMS)
| Method | Path | Notes |
|--------|------|-------|
| GET | `/home/content` | Public; 5-min cache header |
| GET | `/home/assets/{key:path}` | 307 redirect to 15-min presigned R2 GET URL |

### Media
| Method | Path | Notes |
|--------|------|-------|
| POST | `/media/presign` | Protected — returns R2 presigned PUT URL + key |

### Submissions
| Method | Path | Notes |
|--------|------|-------|
| POST | `/submissions/song` | new_song / transfer_song (multipart) |
| POST | `/submissions/album` | new_album / transfer_album (multipart) |
| POST | `/submissions/profile-mismatch` | Profile dispute |
| POST | `/submissions/claim-removal` | Claim removal request |
| POST | `/submissions/insta-link` | Instagram linking request |
| GET | `/submissions/my` | Protected — user's own submissions |

**Release upload rules (`_parse_form`, fixed 2026-12-08):**
- **File-type check = `r2_client.resolve_ext(filename, content_type, kind)`** — accepts a known extension, an alias (`.jfif`/`.jpe` → `.jpg`, `.wave` → `.wav`, `.mpga` → `.mp3`), or else a known MIME type; the stored key uses the canonical extension. The frontend's `resolveExt()` in `src/lib/r2upload.js` implements the **identical** rule — change both together. (Before: the frontend accepted MIME-OR-extension but the backend checked extension only, so e.g. a Windows-saved `.jfif` JPEG passed in the browser and got a 400 on every retry — a paid Single Artist account had 0 submissions after 6 weeks.)
- **All files are validated before any is uploaded** (no orphaned cover when a track is bad). Empty files → 400.
- Uploads **stream** via `r2_client.upload_fileobj` in a threadpool (no `await uf.read()` into RAM, no event-loop blocking); the form is closed afterwards to release spooled temp files.
- Every rejection logs `submission rejected user=… field=… file=… type=… size=… reason=…`; R2 failures log `R2 upload failed user=… key=…` — search Render logs for these when an artist reports "submission failed".
- **Frontend errors:** the four upload pages use `readSubmissionResponse` + `submissionErrorMessage` (`src/lib/r2upload.js`), which surface FastAPI's `detail` (they previously read `err.message`, so every server error showed a generic "Submission failed"), map 401 → "session expired", and network drops → "Upload interrupted (N MB)".

### Admin (X-Admin-Secret header required)
| Method | Path | Notes |
|--------|------|-------|
| GET | `/admin/users` | Paginated users + subscriptions + profiles. `full_name`/`artist_name`/`phone` sourced from `public.profiles` (authoritative) with `auth.users.user_metadata` as fallback for legacy rows. |
| POST | `/admin/users` | Create a pre-confirmed user (bypasses email verification). Body: `{email, password, full_name?, artist_name?, phone?, plan?}`. Upserts profile + assigns plan; `handle_new_user` trigger auto-creates the Free subscription row. Returns 409 on duplicate email. |
| PATCH | `/admin/users/{uid}` | Writes ALL profile fields (including `full_name`/`artist_name`/`phone`) to `public.profiles` first (blocking). Auth `user_metadata` sync is best-effort afterwards — failure logs a warning but never returns 502. Also accepts `plan` (changes subscription plan) and `expires_at` (`"YYYY-MM-DD"` to set end-of-day UTC expiry; `""` to clear to NULL = never expires; omit/null = no change). `expires_at` is applied AFTER `assign_plan()` so it wins when both arrive in the same request. Response includes `expires_at` key only when it was updated. |
| PATCH | `/admin/users/{uid}/password` | Set a new password for any user (admin override). Body: `{password}` (min 6 chars). Passwords are always bcrypt-hashed — plaintext is never stored or retrievable. |
| DELETE | `/admin/users/{uid}` | Delete user (cascades) |
| GET | `/admin/submissions/{category}` | Ordered by `created_at` DESC only — status never affects ordering, so a card's position stays stable across approve/decline and reload (was previously pending-first via an alphabetical status sort; removed 2026-09-01 because it sank just-reviewed cards to the bottom on every refetch). category ∈ `new-songs`, `transfer-songs`, `new-albums`, `transfer-albums`, `profile-mismatch`, `claim-removal`, `insta-link` (new/transfer are split — not combined `songs`/`albums`). Plan badge = user's **live** plan (joined from `subscriptions`), not the stored `user_plan` snapshot. Optional `?q=` (substring match on song/album title from `data` JSONB **or** `user_email`) and `?plan=` (filter by live plan; `all`/blank = no filter) — both applied server-side **after** the live-plan join and **before** pagination, so `total`/`total_pages` reflect the filtered set |
| PATCH | `/admin/submissions/{id}` | Approve / decline; inserts new-artist-queue if approved; fires non-blocking `asyncio.create_task(send_email(...))` to artist via Resend — failure never blocks the response |
| DELETE | `/admin/submissions` | Bulk delete; JSON body `{ids: [...]}` (single or many). Also deletes each row's R2 files (`cover_art_key`/`audio_key`/`songs[].audio_key`) — but only keys **no surviving submission still references** (pre-2026-12 R2 keys are `{artist}/{release}`-derived and not unique per row, so old resubmits share objects). The survivor scan (`_all_referenced_keys`) pages through **every** row via `_fetch_all_rows(..., order="id")` and **fails closed** — any scan error skips R2 deletion entirely (logged). **Incident 2026-12-08:** the scan used to be a bare `select().execute()`, silently capped at 1000 of 3,143 rows, so deleting a duplicate wiped files still used by a surviving row — 13 live submissions (incl. "Badhta Kaanta") lost their files; artists must re-upload (R2 has no versioning). Returns `{deleted: N}` |
| GET | `/admin/new-artist-queue` | Pending queue entries |
| PATCH | `/admin/new-artist-queue/{id}` | Save Spotify + Apple Music links |
| GET | `/admin/purchases` | All paid subscriptions + revenue stats |
| GET | `/admin/home` | Fetch CMS content |
| PUT | `/admin/home` | Update CMS content |
| POST | `/admin/home/artist-image` | Upload artist image to R2 (5 MB, JPEG/PNG/WebP) |
| GET | `/admin/media/download-url` | 15-min presigned R2 GET URL for a key. HEADs the object first (`r2_client.object_exists`) → 404 "File missing in storage" instead of a URL that ends in R2's raw `NoSuchKey` XML |
| POST | `/admin/notifications` | Admin-only; inserts a broadcast row into `public.notifications`; body `{title, body}` |
| GET | `/admin/withdrawals` | All withdrawal requests, **pending first** then newest; each row carries the artist `snapshot` (plan/name/city/state/age) + `payout_details`. `snapshot.plan`/`plan_name` are overwritten with a **live join against `subscriptions`** (same source/pattern as `/admin/users` and `/admin/submissions`) before returning — the stored value is frozen at request time (fixed 2026-10-01; was showing every artist as Free). Returns `{requests, total_pending}` |
| PATCH | `/admin/withdrawals/{id}` | Mark request **paid** or **declined** (`{status:"paid"\|"declined", admin_note}` — `admin_note` is **required**, 1-500 chars, shown to the artist on `/withdrawals/me`); sets `processed_at`. **Only a `pending` row can be reviewed** — anything else → 409, and the update is conditional on `status='pending'` (race guard). Paid: adds `amount` to `artist_balances.total_withdrawn` (`add_to_total_withdrawn`) then recomputes — **required**, because `recompute_balance()` only subtracts *pending* requests; before 2026-12-08 this step was missing, so every later recompute resurrected paid money and artists re-withdrew it (repaired by `migration/repair_paid_withdrawals_20261208.py`). Declined: calls `recompute_balance()` for that artist — since the amount was reserved (zeroed out) but never added to `total_withdrawn`, dropping the row out of "pending" naturally releases it back into `available_balance`, same ledger-recompute pattern as `/admin/balance-adjustments`. Response includes `balance` (the recomputed object, for both paths) |
| DELETE | `/admin/withdrawals/{id}` | Delete a request. Only credits `amount` back to `artist_balances.available_balance` if the row was still **pending** (never reviewed) — a **declined** row already had its amount restored via `recompute_balance` above, so crediting again here would double-count; a **paid** row stays counted as withdrawn |
| GET | `/admin/artist-earnings` | `?email=` exact lookup → `{artist, rows: song_stats[], adjustments: balance_adjustments[]}` for one artist. `?q=` name-search mode (searches `profiles.artist_name`) → candidate list `{email, artist_name}[]` for the admin to pick from, then re-query with `?email=` |
| POST | `/admin/balance-adjustments` | Manual credit/debit to an artist's balance. Body `{user_email, amount: "<signed decimal string>", comment}` — `amount` nonzero, `comment` required (shown to the artist, see `/withdrawals/me` below); a debit whose magnitude exceeds the artist's current `total_earned` is rejected (can't go negative). Inserts an immutable row into `public.balance_adjustments` (migration 0012), calls `recompute_balance()`, returns `{ok, balance, adjustment}` |
| DELETE | `/admin/balance-adjustments/{id}` | Removes one adjustment row and recomputes the balance — since `total_earned` is always re-derived from the ledger tables (not stored independently), deleting fully reverses the adjustment's effect with no separate credit-back logic. Returns `{ok, balance}` |
| POST | `/admin/song-stats` | Manual single-row add (one song/platform/month at a time) — the row-by-row fallback the bulk Excel import (below) exists to avoid for monthly reports |
| PATCH | `/admin/song-stats/{row_id}` | Edit one `song_stats` row |
| DELETE | `/admin/song-stats/{row_id}` | Delete one `song_stats` row |
| GET | `/admin/song-stats/submissions/{email}` | This artist's submissions (title + type + status) — powers the manual-add modal's song picker |
| GET | `/admin/fx-rate` | Returns the **centrally-stored** USD→INR rate used by every subsequent Excel import for every artist: `{usd_to_inr: float\|None, updated_at: str\|None}` (both null until an admin sets it once via PUT). Set once here — never re-entered per artist/per upload |
| PUT | `/admin/fx-rate` | Body `{usd_to_inr: "83.50"}` (Decimal string, must be `> 0` else 422). Upserts `fx_rate_settings` id=1. Every future `/admin/song-stats/import` call for any artist immediately picks up the new rate — no redeploy, no per-upload field |
| GET | `/admin/pricing` | Plans & Offers screen data, read fresh: `{plans:[{plan,name,price_inr,offer_price_inr,offer_pct,updated_at}], offers:[{id,name,label,enabled,starts_at,ends_at,prices,status}], active_offer_id}`. `status` ∈ `live`/`scheduled`/`ended`/`off`. 502 "run migration 0019" if the tables are missing |
| PUT | `/admin/pricing/plans` | `{prices: {plan: int}}` — set main prices (whole rupees ≥ 1; Free is fixed at 0 → 422). Takes effect for checkout and every pricing page within ~60s (the writing worker immediately) |
| POST | `/admin/pricing/offers` | Create an event. `{name, label?, enabled, starts_at, ends_at, prices: {plan: int\|null}}`. Timestamps **must carry a UTC offset** (naive → 422; the admin UI sends IST `+05:30`). Validation (`pricing.validate_offer`): `ends_at > starts_at`, each offer ≥ ₹1 and **strictly below** that plan's main price, Free never discounted, unknown plan → 422, at least one plan priced. Null/absent plan = not discounted |
| PATCH | `/admin/pricing/offers/{id}` | Partial edit (name/label/enabled/window/prices); merged with the stored row and re-validated as a whole. 404 if unknown |
| DELETE | `/admin/pricing/offers/{id}` | Remove an event |
| POST | `/admin/song-stats/import` | **Bulk per-artist Excel import** — zero AI/LLM parsing, pure deterministic column matching. Multipart `file` (`.xlsx` only, ≤10 MB) + `email` (`Form`) — **no rate field**; the rate always comes from `fx_rate_settings` (fetched fresh at the top of the handler). 422 `{"error": "usd_to_inr_not_set", ...}` before touching the file if no rate was ever set. Required columns (case-insensitive): `Song, Streams, Revenue, Month, Year, Platform`; missing any → 422 naming them. `Country`/`ArtistName` optional. Rows capped at 20,000 (422 beyond that); blank rows skipped; `Month` must be a full English name; `Streams`/`Revenue`/`Year` must be numeric and non-negative (422 with the exact row number otherwise). Rows are aggregated across `Country` (grain is `song, platform, month, year` — song_stats has no country column), `Revenue` (USD) × the stored rate → INR. Songs already on file (normalized-title match) get their `submission_id`/`artist_name` reused and are updated; unrecognized titles are inserted new, with `submission_id` best-effort resolved from this email's `submissions` (same title-fallback `admin_list_artist_submissions` already uses) and `artist_name` taken from the email's existing song_stats or, failing that, the file's own `ArtistName` column. Written via the same idempotent `song_stats.upsert(..., on_conflict="user_email,song_title,platform,period_month,period_year")` the manual-add endpoint uses — re-uploading the same file/month overwrites cleanly, never double-counts. Calls `recompute_balance()` afterward. Returns `{"imported": {songs_new, songs_updated, rows_written, total_streams, total_revenue_inr}, "rows": [...], "balance": {...}, "warnings": [...]}` — `warnings` fires when the file's `ArtistName` doesn't normalize-match the artist_name already on record for this email (wrong-file-wrong-account sanity check) |

### Artist reviews (home "Our Artists & Projects" + "Trusted by thousands", /reviews pages)
| Method | Path | Notes |
|--------|------|-------|
| GET | `/reviews?kind=` | Public — published rows of `artist_reviews`, `sort_order` ASC; `kind` ∈ `showcase`/`quote`. Returns `[]` (not 500) if migration 0017 hasn't run. `Cache-Control: public, max-age=60` |
| GET | `/reviews/{slug}` | Public — 404 unless published |
| GET/HEAD | `/reviews/media/{key:path}` | Public — **streams** the R2 object (not a presigned redirect) so review videos/images have a stable, crawlable URL for Google's `VideoObject.contentUrl`. Passes `Range` through (206 + `Content-Range`, 416 on bad range), `Accept-Ranges: bytes`, 1-day cache. Only `reviews/` keys; anything else → 404 |
| POST | `/admin/reviews/spotify-lookup` | Admin — body `{url, kind}` → `{kind, url, name, artist_name, image_url}`. `showcase` needs a **track** link, `quote` an **artist** link (422 with a readable message otherwise) |
| GET | `/admin/reviews` | Admin — every row (both kinds, drafts included). 503 with "run migration 0017" if the table is missing |
| POST | `/admin/reviews` | Admin — creates a **draft**. Looks up Spotify, builds the SEO slug `{artist}-tunefry-review` (`-2`, `-3` on clash; non-Latin names fall back to the track name, then `artist-{hex8}`), copies the Spotify cover (showcase) or profile photo (quote) into R2 as `reviews/{slug}.jpg` / `reviews/{slug}-spotify-profile.jpg`. If the copy fails (or R2 is off) the Spotify CDN URL is stored in the key column instead — `media_url()` passes full URLs through |
| PATCH | `/admin/reviews/{id}` | Admin — partial update (`clear_rating` to null the rating; `spotify_url` re-fetches and overwrites the image under the same name). **Slug never changes** (stable URLs). Publishing is validated by `publish_problem()`: showcase needs artist name + cover + video + ≥40 chars of quote/transcript (each review is its own indexable page — a video alone is thin content); quote needs name + ≥20 chars. Editing a live row may not make it unpublishable. First publish sets `published_at` |
| POST | `/admin/reviews/{id}/video` | Admin — multipart `file` (mp4/m4v/webm/mov by extension or MIME, ≤200 MB) + optional `duration_s` (read from `<video>` metadata in the admin browser; no ffmpeg server-side). Streams via `upload_fileobj` in a threadpool (same path as WAV submissions — no R2 CORS dependency). Key = `reviews/{slug}{ext}`; an old key with a different extension is deleted |
| PUT | `/admin/reviews/order` | Admin — `{ids: [...]}` → `sort_order` = index |
| DELETE | `/admin/reviews/{id}` | Admin — deletes the row, then best-effort `delete_keys` for its `reviews/` objects (keys are unique per slug, never shared; Spotify-URL fallbacks are skipped) |

**SEO model (researched 2026-12-16):** Google's review-snippet policy makes reviews a business hosts about itself ("self-serving", `Organization`/`LocalBusiness` as `itemReviewed`) **ineligible for star rich results** — no penalty, just no stars. So the frontend never emits `AggregateRating`; the value is the per-artist indexable page (`/reviews/{slug}`, title `{Artist} Tunefry Review: Video Testimonial`), `VideoObject` (video results; needs a stable `contentUrl`, hence the streaming proxy / `R2_PUBLIC_BASE_URL`), `Review`+`Person(sameAs: Spotify)` entities, and `<video:video>` entries in `/sitemap.xml`. Stars in Google need third-party reviews (Google Business Profile, Trustpilot). Spotify metadata uses public `og:` tags (track: `og:description` = "Artist · Album · Song · Year") because the Web API's client-credentials access is being phased out (Premium-only dev mode since Feb 2026). Only `open.spotify.com` pages and `i.scdn.co`/`*.spotifycdn.com` images are ever fetched (SSRF guard).

Frontend: `src/lib/reviews.js`, `src/seo/reviewSeo.js` (titles/meta/JSON-LD, unit-tested), `src/components/ArtistFlipCard.jsx` + `QuoteCard.jsx`, pages `Reviews.jsx` (`/reviews`) and `ReviewPage.jsx` (`/reviews/:slug`), admin `src/pages/admin/ReviewsManager.jsx` (two instances in `MasterHomeView`). Home falls back to legacy `home_content.artists`, then placeholders, until a showcase review is published; the quote section falls back to the old hard-coded six.

### Notifications
| Method | Path | Notes |
|--------|------|-------|
| GET | `/notifications/announcements` | Protected (auth cookie required); merges two queries — broadcasts (`recipient_email IS NULL`) + this user's own personal rows (`recipient_email = current_user.email`, lowercased) — sorted `created_at DESC`, capped at 20 total. Blog approve/decline notifications are personal rows inserted directly by `blog/service.py`, not via `POST /admin/notifications` (which stays broadcast-only). |

### Tunefry Daily (blog)
| Method | Path | Notes |
|--------|------|-------|
| GET | `/blog/categories` | Public — fixed 4-category list `[{id, label}]` (`artist_journey`, `song_release`, `informative`, `success_story`) |
| GET | `/blog/credits/me` | Protected — `{free_article_used, credits_remaining, can_publish}`; drives the `AiBlog.jsx` paywall |
| POST | `/blog/credits/order` | Protected — body `{pack: "single"\|"bundle_20"}` → Razorpay order; amount server-derived (₹49 / ₹799, `PAYMENT_AMOUNT_DIVISOR`-aware) |
| POST | `/blog/credits/verify` | Protected — verifies HMAC-SHA256; inserts `blog_credit_purchases` row (unique `razorpay_payment_id` = replay guard) then grants credits. On a post-insert grant failure, returns `200 {"credited": false, "support_note": "..."}` rather than a 5xx — the purchase is never left silently unresolved |
| POST | `/blog/images` | Protected — artist's own single cover-image upload, **WebP only** (checked by magic bytes `RIFF....WEBP`, not just content type; ≤5 MB). Optional form field `title`; the artist name comes from the session (never the request, never the email). → `{"key": "blog/{artist}-{title-words}-blog-{6hex}.webp"}` (SEO file name, see `service.image_key`) |
| GET | `/blog/assets/{key:path}` | Public — 307 redirect to a 15-min presigned R2 GET; 404 unless `key` starts with `blog/` |
| POST | `/blog/submit` | Protected — **consumes a publish credit first** (402 `{"error": "no_publish_credits"}` if none left — free article already used and `credits_remaining == 0`); creates a `pending` row, `author_type="artist"`. No AI call happens here — the artist's draft is stored as-is (`original_title`/`original_body`) |
| GET | `/blog/mine?status=` | Protected — the current user's own posts (optionally filtered by status); powers `Daily.jsx`'s published-articles grid |
| GET | `/blog/posts?category=&q=&page=&per_page=` | Public — paginated, `status="approved"` only, `published_at DESC`, `per_page` capped at 15. Optional `q` does a case-insensitive substring match against each post's rendered title/body (`final_title or original_title` / `final_body or original_body`, same resolution as `to_summary()`) — applied **in-Python** after the category-filtered fetch and before pagination (same convention as `admin/router.py`'s submissions search), not a Supabase `.ilike()` call. Each `PostSummary` now also carries `excerpt` — a whitespace-collapsed, ~140-char word-boundary-truncated preview computed in `to_summary()` from `final_body or original_body` (purely additive field; `to_detail()` inherits it unused) |
| GET | `/blog/posts/{slug}` | Public — 404 unless `status="approved"`. Also resolves a slug from `previous_slugs` (migration 0018): the returned post carries its **current** `slug`, and the frontend SSR (`src/ssr/loaders.js`) answers with a 301 to it. `PostDetail` now also returns `focus_keyword`, `meta_description`, `image_alt`, `updated_at` |
| GET | `/blog/posts/{slug}/related?limit=` | Public — same-category posts, excludes current, newest first, `limit` capped at 12 |
| GET | `/admin/blog/{author_type}` | Admin — `author_type` ∈ `artist`/`tunefry`; optional `?status=` filter; returns `list[AdminPost]` (includes `original_title`/`original_body` + `final_title`/`final_body`, unlike the public `PostSummary`/`PostDetail` shapes which never expose the artist's raw draft or `author_email`) |
| POST | `/admin/blog/images` | Admin — cover-image upload for the Tunefry compose flow (called up to twice, for the optional 2nd inline image). Same WebP-only rule and SEO key as `/blog/images`; form fields `title` and `author_name` (default `Tunefry`) |
| POST | `/admin/blog/enhance` | Admin — **AI Enhance** (`ai.enhance_article`). Body `{title, body, author_name?, focus_keyword?, post_id?}` → `{title, slug, focus_keyword, meta_description, body, checks}`. Targets ONE focus keyword (given, or picked by the model): keyword near the start of a ≤60-char title with the artist name, in the slug (`{artist}-{title words}-blog`), in the first sentence, in ≥1 of 2–4 `## ` H2s, ~0.5–1.5% density, 140–160-char meta description; bullets/comparison tables only where facts support them. `seo_checks()` verifies the reply; any miss → exactly one corrective retry naming the misses (keeps the better attempt). Slug is normalised + made unique (`exclude_id=post_id`). Used by both admin tabs; `/admin/blog/rewrite` stays as the legacy title/body-only call |
| GET | `/admin/blog/slug/suggest?title=&author_name=&slug=&exclude_id=` | Admin — `{slug, available, suggestion}` for the live slug field. Two path segments on purpose: `/admin/blog/slug-suggest` would be captured (and 422'd) by `GET /admin/blog/{author_type}` |
| PATCH | `/admin/blog/{post_id}/edit` | Admin — edit a **published** (`approved`) post in place: title, body, category, 1–2 `cover_image_keys`, SEO fields, optional `slug` + `confirm_slug_change`. Sets `updated_at` explicitly (the column has no trigger; it feeds JSON-LD `dateModified` and the sitemap `<lastmod>`). Keeps `status`, `published_at`, flags, author and original copy. **Sends no notification.** Image keys dropped from the post are deleted from R2. URL kept unless a new slug is confirmed (old one goes to `previous_slugs` and keeps redirecting). 400 `not_editable` for pending/declined posts, 409 `slug_taken` with a suggestion |
| POST | `/admin/blog/rewrite` | Admin — body `{title, body}` → `ai.rewrite_article()` (OpenAI) → `{title, body}`. Used from both the Artist review tab (rewriting a submitted draft) and the Tunefry compose tab. 503 if `OPENAI_API_KEY` unset; 502 on an OpenAI API error (no silent fallback). **Artists never see this endpoint or its output** — admin-only, and the rewritten copy only reaches the public site if the admin then approves/publishes it |
| PATCH | `/admin/blog/{post_id}` | Admin — reviews an **artist** submission. Body `{status: "approved"\|"declined", admin_note?, final_title?, final_body?}`. `approved` requires non-empty `final_title` + `final_body` (400 otherwise — the admin must have written or AI-rewritten-and-edited the publishable copy; the artist's own draft is never auto-published verbatim). `declined` requires a non-empty `admin_note` (400 otherwise), shown to the artist. Approve sets `published_at=now()`. Either outcome inserts one personal notification row (`recipient_email` = that artist's email) — this artist only, never a broadcast |
| DELETE | `/admin/blog/{post_id}` | Admin — deletes a `blog_posts` row outright (any status — approved, declined, or pending). Best-effort R2 cleanup of `cover_image_keys` afterward (`delete_keys()`, logged-but-non-blocking on failure, same accepted-risk pattern as `delete_submissions`) — safe unconditionally here since blog image keys are always a fresh `uuid4().hex`-named object per upload, never shared across rows (unlike submission R2 keys). 404 via `ReviewError("not_found")` if the id doesn't exist |
| POST | `/admin/blog/tunefry` | Admin — direct-publish: body `{final_title, final_body, category, cover_image_keys, slug?, focus_keyword?, meta_description?, image_alt?}` (1–2 keys; slug defaults to `tunefry-{title words}-blog`, taken → 409 `{error:"slug_taken", suggestion}`); creates `author_type="tunefry"`, `status="approved"`, `published_at=now()` — no separate review step. Optional `publish_at` (must carry a UTC offset and be in the future, else 422) **schedules** the post: `published_at` = that time, and every public read (`list_public_posts`, `get_post_by_slug` incl. old slugs, `list_related_posts`) hides it until then via `service._visible()`. No cron, no migration |
| PATCH | `/admin/blog/{post_id}/flags` | Admin — body `{is_featured?, is_popular?}`; 400 if the post isn't `status="approved"`. Backs the "Tunefry Daily — Featured / Popular" curation card in `MasterHomeView` (`SecretPanel.jsx`) |

**Slugs and body format (2026-12-16)**:
- Slugs are `{artist}-{title words, stop-words dropped}-blog` (`service.build_slug`, ≤75 chars before `-blog`, ASCII-transliterated), with `-2`, `-3` before `-blog` on a clash (no uuid). A clash also counts any post's `previous_slugs`.
- On submit the slug is provisional. `PATCH /admin/blog/{id}` takes `slug`, `confirm_slug_change`, `focus_keyword`, `meta_description`, `image_alt`. On a **first** approval the slug is the admin's choice, or is rebuilt from the author + final title.
- A **live** post (approved with `published_at`) keeps its URL unless the admin sends a new `slug` **and** `confirm_slug_change: true` (otherwise 400 `slug_change_needs_confirm`); the old slug is pushed onto `previous_slugs` so it keeps redirecting. Re-approving a live post keeps its `published_at`.
- Posts published before this change keep their old `title-a1b2c3` slugs.
- **Body format**: still plain text in `final_body`, now with a markdown subset that the frontend parses (`src/lib/blogBody.js`, no HTML):
  - `## ` / `### ` headings
  - `- ` bullets and `1. ` numbered lists
  - pipe tables with a `|---|` row
  - `####` headings, `**bold**`, `*italic*` (not `_x_`), `<u>underline</u>`
  - links `[text](url)` / `[text](url "nofollow")` (only http(s), mailto, `/path`, `#id`; external open in a new tab)
  - `![alt](blog/key)` on its own line places a non-cover image (the 2-image limit is unchanged)
- `service.plain_text()` strips that syntax for excerpts: change it together with `blogBody.js`. Old posts render unchanged.
- Editor (frontend `components/blog/`): artists get headings, emphasis and lists (`ARTIST_BODY_TOOLS`); links, images, H4 and tables are admin-only buttons. Drafts auto-save to `localStorage`.
- Without migration 0018, writes drop the SEO columns (`_is_missing_column` retry) and old-slug lookups are skipped.

**Publish-credit model**: every artist gets exactly **one free article, lifetime** (not
monthly/recurring) — tracked as `blog_publish_credits.free_article_used`. After that,
`credits_remaining` (bought via `POST /blog/credits/order` + `/verify`, packs `single`=₹49→1
credit or `bundle_20`=₹799→20 credits) must be > 0 to submit. A credit/the free-article flag is
consumed at **submission time** (`POST /blog/submit`), not at admin approval — this is a
per-submission publishing fee, independent of whether the admin later approves or declines it.
No distributed locking on the read-modify-write credit decrement (same accepted-risk class as
`earnings/service.py`'s `recompute_balance` — worst case with concurrent tabs is one extra
pending post, never a money-loss bug since the artist already paid for the credit, not for
approval).

**AI rewrite boundary**: `ai.rewrite_article()` is called ONLY from the two admin endpoints above
— there is no artist-facing rewrite endpoint, and the artist's `original_title`/`original_body`
columns are never overwritten. `AdminPost` (admin-only response shape) exposes both the original
draft and the final admin-edited copy side by side; the public `PostSummary`/`PostDetail` shapes
expose only `title`/`body` (aliased from whichever is published) and never `author_email`.

**AI rewrite prompt (`app/modules/blog/ai.py`)**: the system prompt bans comma-chained "X, and Y,"
constructions (not just the earlier-banned "not only...but also"/stacked-"which" tics), and
`random.choice`s one of six `_TUNEFRY_ANGLES` per call to naturally weave a differently-phrased
Tunefry/artist-hustle mention into the body each time (never a fixed repeated blurb). The body
must land in **200–1000 words**; `rewrite_article()` enforces this with exactly one corrective
retry (`_call_openai()` extracted as a reusable helper) if the first attempt's word count falls
outside that range — the retry names the actual count and required range. If the retry also
misses the range, or the retry call itself errors, the function returns the best available output
anyway (never raises) — the admin always reviews/hand-edits `final_title`/`final_body` before
approving, so an off-range draft is a quality nit, not a correctness bug.

### Earnings / Withdrawals
| Method | Path | Notes |
|--------|------|-------|
| GET | `/earnings/me` | Protected — `{total_streams, total_revenue, available_balance, monthly[], platforms[], songs[]}` from `public.song_stats`, scoped by `current_user.email`. `monthly` = all-songs aggregated monthly totals (sorted chronologically); `platforms` = all-songs aggregated platform totals (sorted by streams desc). `period_month` in `song_stats` is a **full name string** (`"January"` … `"December"`), not a number — chart components must use name-keyed lookups, not array indexing. `total_revenue` includes referral commissions (`referral_earnings` sum folded in — see `get_earnings_summary` in `earnings/service.py`) so it stays consistent with `available_balance`/`artist_balances.total_earned`; the per-song/per-month/per-platform breakdowns stay stream-only (referral money has no song/month association, so only the top-level aggregate changes). **`total_revenue` is ALWAYS computed live from `song_stats` — writing to `artist_balances.total_earned` alone (e.g. a report import) has zero effect on this field.** For the ~2318 users covered by the 2026-09-02 legacy consolidation, `song_stats` was rebuilt from `Combined_Artist_Legacy_Report.xlsx` (see [`migration/LEGACY_BALANCE_CONSOLIDATION_2026-09.md`](migration/LEGACY_BALANCE_CONSOLIDATION_2026-09.md)): ~411 of them have real per-song rows (song title, streams, income) recovered from the report's individual per-artist sheets, tagged `platform_group = "Other"` and `platform = "Legacy Import"` since the source doesn't join per-song data to a specific DSP platform or exact month; the remaining ~1910 (matched only via the report's `Legacy_Only_Users` sheet, which has no per-song detail at all) show a single honestly-labeled aggregate row, `songs[]`/`monthly[]`/`platforms[]` for those users will show only that one entry until new real data is ingested alongside it. |
| GET | `/earnings/me?months=N` | Same payload restricted to the **trailing N months ending at the artist's LATEST month with data** (not today — data lands months late, so a today-anchored window would be empty). N must be 1–60, else ignored (all time). Adds `period: {months, from:{month,year}, to:{month,year}}` (null when all-time). A filtered `total_revenue` is **song royalties only** — referral bonuses have no month, so they are included only in the all-time figure (which must keep matching `artist_balances`). Drives the Overview range picker + Streaming Velocity. Caveat: the `Legacy Import` lump is stamped with a single month, so a window containing that month contains the whole lump |
| GET | `/earnings/balance` | Protected — `{available_balance, total_earned, total_withdrawn, min_withdrawal: 1500, eligible}` from `public.artist_balances` |
| GET | `/earnings/releases` | Protected — `{releases: [{submission_id, streams, revenue}], unmatched_streams, unmatched_revenue}`; one-pass per-release rollup for the Releases table. matched + unmatched always equals the artist's total streams |
| GET | `/earnings/songs/{submission_id}` | Protected — per-release platform-group breakdown (`platforms[]`, majors + `Other`) + monthly trend (`monthly[]`), plus `total_streams`, `total_revenue`, `matched_titles`, and `reason` (`ok` / `not_live` = release not approved / `no_match` = live but no stats attributed) |
| GET | `/earnings/tracks/detail?title=` | Protected — same shape, keyed on the exact `song_stats.song_title`; used by Stats > Your Tracks for rows with no `submission_id` |
| GET | `/withdrawals/me` | Protected — the user's own withdrawal request history |
| POST | `/withdrawals` | Protected — creates a **full-balance** payout request. Amount is server-derived from `artist_balances` (never trusts client), must be ≥ ₹1500; snapshots artist plan/name/city/state/age-from-DOB + `payout_details` (UPI or bank); on success **zeroes** `available_balance`. 400 if below the minimum. Admin later marks it paid or deletes it |

**Frontend route `/stats/track?title=` (2026-12-19)** renders `ReleaseDetail.jsx` for a Your Tracks row (title-keyed, via `/earnings/tracks/detail`), while `/releases/:submissionId` serves Your Releases. Dashboard URLs are listed explicitly in the frontend `vercel.json`; **every new dashboard route needs its own `"destination": "/app-shell"` rewrite** or a hard refresh falls through to `/api/ssr` and 404s. Overview's Streaming Velocity bars are built from `GET /earnings/me` `platforms[]` (`src/lib/velocity.js`, sqrt-scaled — one group usually holds ~99% of streams), honouring the UGC toggle.

**Release ↔ stats linkage is by TITLE, not `submission_id` (2026-12-19).** `song_stats.submission_id` is NULL on ~97% of rows (368 of 12,897 in prod) — the legacy consolidation and most ingest tiers never resolved one — so `GET /earnings/songs/{id}` used to return nothing and every Release Detail page said "No stream data yet" (the Releases table also hardcoded `0`). `earnings/matching.py` (pure, no I/O) now binds a user's stats titles to their own submissions at read time: `[..]`/`(..)` stripped, punctuation dropped, uppercased; a stats title binds when its tokens appear contiguously in a release title (`song_title`, `album_name`, or any `songs[].song_title`), longest stats title first, tightest fit wins, a bound slot is consumed (so `SACHCHAI 2` can't also claim `Sachchai`), and any ambiguity across submissions stays **unmatched** — never guessed. Rows that do carry a `submission_id` are honoured as-is. No writes anywhere; self-heals as new stats land. Typos between a submission title and the DSP title (e.g. `KHAL KHATAM` vs `KHEL KHATAM`) remain unmatched and still show under Stats > Your Tracks. **Known data limit:** ~85% of all streams sit on the synthetic `Legacy Import` platform (one aggregate row, one month stamp per user), so most artists' release pages can only show a single bar / `Other` slice until real DSP reports are ingested for those periods.

### Refer & Earn
| Method | Path | Notes |
|--------|------|-------|
| GET | `/referrals/me` | Protected — `{referral_code, referred_count, referrals: [{email, plan, joined_at}], total_referral_earned}`. Referral code is lazily generated + persisted to `profiles.referral_code` on first call (no backfill needed for pre-existing users). |

**Referral commission model**: each user has a deterministic referral code
(`"TF" + user_id.hex[:8].upper()` — pure string derivation, no randomness, no
external calls, no collision-checking needed). A signup with `referral_code`
set (`SignUpRequest.referral_code`, optional) records a `public.referrals`
row (migration 0010) linking referrer → referred user; a bad/unknown code
never blocks signup. Whenever the referred user's plan activates, the
referrer gets **10% of that plan's price**, credited to their *existing*
`artist_balances.available_balance` (via `earnings.service.recompute_balance`,
which now also sums `referral_earnings` — migration 0010's immutable audit
ledger — alongside `song_stats`). This repeats on every future purchase, not
just the first. `referrals.service.credit_referral(...)` is called explicitly
from three sites (NOT baked into `billing.service.assign_plan`, which stays a
pure persistence function):
- `billing/router.py` `verify_payment_and_upgrade` — always credits; the
  existing replay-protection check guarantees every call here is a genuinely
  new payment.
- `admin/router.py` `admin_create_user` — always credits (first plan grant).
- `admin/router.py` `update_user` (`PATCH /admin/users/{uid}`) — credits
  **only if** the requested plan differs from the subscription row's plan
  *before* the call, so an admin resaving unrelated profile fields (which
  still sends the same `plan` value) can't double-credit.
- **`POST /billing/change-plan` (dev-only QA endpoint) deliberately never
  credits** — it must never fabricate wallet balance during testing.

## Plans / entitlements

| Plan | Price | Royalty | Max Releases | Max Artists | Notable features |
|------|-------|---------|-------------|------------|-----------------|
| Free | ₹0 | 75% | 10 | 1 | Singles only |
| Single Song | ₹299 | 85% | 1 | 1 | Singles only |
| Starter | ₹999/yr | 90% | ∞ | 1 | + Content ID, Instagram linking |
| Single Artist | ₹1,599/yr | 100% | ∞ | 1 | + Albums, transfers, playlist pitching |
| Double Artist | ₹2,999/yr | 100% | ∞ | ∞ | + Custom label name |
| Label | ₹6,999/yr | 100% | ∞ | 5 | + Custom label; ₹1,260/extra artist |

**Feature enum** (gating keys): `RELEASE_SINGLE`, `RELEASE_ALBUM`,
`TRANSFER_SINGLE`, `TRANSFER_ALBUM`, `PLAYLIST_PITCHING`, `INSTAGRAM_LINKING`,
`CONTENT_ID`, `CUSTOM_LABEL`.

- Canonical matrix in `billing/plans.py` → `PLAN_SPECS` dict. Frontend mirrors
  feature keys in `src/lib/billing.js`; full entitlement map fetched from
  `/billing/me`.
- **`max_artists`** is the number of *main-artist credits allowed per song/track*
  in the upload forms (`songs[].main_artists[]`) — not artist-profile/label seats.
  `None` (backend) / `Infinity` (frontend `PLAN_MAX_ARTISTS`) means unlimited, same
  convention as `max_releases`. Double Artist was changed to unlimited on
  2026-09-14 (previously capped at 2). Enforced **only** in the frontend
  (`planMaxArtists()` in `src/lib/billing.js`, consumed by `NewSong.jsx` /
  `NewAlbum.jsx` / `TransferSong.jsx` / `TransferAlbum.jsx`) — there is no
  server-side check in `app/modules/submissions/router.py` (no schema module
  exists for submissions at all).
- Gate domain routes: `Depends(require_feature(Feature.X))` → 403 with
  `{error, feature, current_plan, required_plan}`.
- **Plan in JWT** stamped by Postgres access-token hook
  (`custom_access_token_hook`); gating reads JWT (zero DB calls). Display
  reads `public.subscriptions` directly.
- **DB invariant**: `handle_new_user` trigger auto-creates a Free row for every
  new user (email, Google OAuth, admin) — app layer never assigns the default.
- Expired / cancelled subscriptions degrade to Free automatically in both hook
  and `service.effective_plan()`.

## Database schema

All migrations are SQL files run once manually in Supabase SQL editor:

| File | Creates |
|------|---------|
| `0001_subscriptions_and_auth_hook.sql` | `public.subscriptions`, `handle_new_user` trigger, `custom_access_token_hook` |
| `0002_profiles.sql` | `public.profiles`, `handle_new_user_profile` trigger |
| `0003_home_content.sql` | `public.home_content` (singleton id=1) |
| `0003_submissions.sql` | `public.submissions` (type, status, data JSONB) — **note: same prefix as above; run both** |
| `0004_apple_music_and_new_artist_queue.sql` | `profiles.apple_music_url`, `public.new_artist_queue` |
| `0005_plan_confirmed.sql` | `subscriptions.plan_confirmed` boolean (default false; backfills paid users to true) |
| `0006_notifications.sql` | `public.notifications` (id UUID PK, title TEXT, body TEXT, created_at TIMESTAMPTZ); no RLS — read/write via service-role only through API |
| `0007_backfill_profile_names.sql` | One-time backfill: copies `full_name`/`artist_name`/`phone` from `auth.users.raw_user_meta_data` → `public.profiles` for rows where the column is NULL/empty. COALESCE-safe — never overwrites existing values. Run Step 1 (SELECT) first as dry-run, then Step 2 (UPDATE). |
| `0008_earnings.sql` | `public.song_stats` (per song × platform-group × month; `revenue NUMERIC(20,10)`; UNIQUE `(user_email, song_title, platform, period_month, period_year)` → monthly upsert is idempotent), `public.artist_balances` (per-user `total_earned`/`total_withdrawn`/`available_balance`, all `NUMERIC(20,10)`), `public.withdrawal_requests` (payout queue; `amount`, `status` ∈ `pending`/`paid`, `method`, `payout_details` JSONB, `snapshot` JSONB). RLS: authenticated read-own by JWT email/uid; service-role writes only. Populated by `migration/ingest_streams.py`. |
| `0009_custom_label_name.sql` | `profiles.custom_label_name TEXT` — stores the custom label name for Double Artist / Label plan artists. Editable by admin via `PATCH /admin/users/{uid}` and by the artist via `PUT /profile/me` (gated by `CUSTOM_LABEL` entitlement in the frontend). In `EDITABLE_FIELDS` in `profile/service.py`. |
| `0010_referrals.sql` | `profiles.referral_code TEXT UNIQUE` (lazily populated, not backfilled), `public.referrals` (referrer_user_id, referred_user_id UNIQUE, referral_code_used), `public.referral_earnings` (immutable audit ledger: referrer_user_id/email, referred_user_id, plan, amount, source, payment_ref). See "Refer & Earn" under Endpoints for the crediting model. |
| `0011_fx_rate_setting.sql` | `public.fx_rate_settings` — singleton table (same shape as `0003_home_content.sql`), `id integer PK`, `usd_to_inr numeric(10,4)`, `updated_at`. No seed row (`GET /admin/fx-rate` returns nulls until an admin sets it once via `PUT`). RLS enabled, no policies — service-role only. Backs the centrally-set conversion rate used by `POST /admin/song-stats/import` (see Admin endpoints) — set once, applies to every artist's uploads automatically. |
| `0012_balance_adjustments.sql` | `public.balance_adjustments` (immutable audit ledger for manual admin balance corrections: `id`, nullable `user_id`, `user_email`, signed `amount NUMERIC(20,10)` — positive = credit, negative = debit — required `comment`, `created_at`). Index on `user_email`. RLS: read-own; service-role writes only. Same immutable-ledger pattern as `referral_earnings` (0010) — `recompute_balance()` and `ingest_royalty_report.py` both sum it into `total_earned` so a manual adjustment survives every future recompute instead of being overwritten. See `POST/DELETE /admin/balance-adjustments` under Admin endpoints. |
| `0013_blog_posts.sql` | `public.blog_posts` — Tunefry Daily posts. `id`, `slug` (unique index), `author_type` (`artist`\|`tunefry`), `author_email`, `author_name`, `category` (`artist_journey`\|`song_release`\|`informative`\|`success_story`), `status` (`pending`\|`approved`\|`declined`, default `pending`), `original_title`/`original_body` (artist's raw draft — immutable, never overwritten, doubles as the admin's AI-rewrite input), `final_title`/`final_body` (nullable until approved; the **only** copy ever rendered publicly), `cover_image_keys JSONB` (ordered array — index 0 = card thumbnail + article hero, index 1 = optional Tunefry-only inline image, never more than 2), `admin_note`, `is_featured`/`is_popular` booleans, `reviewed_at`, `published_at`, `created_at`/`updated_at`. Indexes for public listing (`status, category, published_at DESC`), related-articles (`category, published_at DESC WHERE status='approved'`), admin tabs (`author_type, status, created_at DESC`), and "my posts" (`author_email, status, created_at DESC`). RLS: authenticated reads own rows (any status) or any approved row; anon reads approved rows only; all writes service-role only. |
| `0014_notifications_targeting.sql` | Additive: `public.notifications.recipient_email TEXT` (nullable) + index on `(recipient_email, created_at DESC)`. `NULL` = existing broadcast behavior (shown to everyone), unchanged for every pre-migration row; non-null = personal notice shown only to that one email — used by blog approve/decline. See `GET /notifications/announcements` under Notifications endpoints. |
| `0015_blog_publish_credits.sql` | `public.blog_publish_credits` — live per-user ledger, `user_email` PK, `free_article_used` boolean (default false), `credits_remaining` integer (default 0), `updated_at`; read-modify-write on submit/purchase, same no-distributed-locking convention as `recompute_balance()`. `public.blog_credit_purchases` — immutable audit ledger (same pattern as `referral_earnings`/`balance_adjustments`): `user_email`, `razorpay_order_id`, `razorpay_payment_id` **UNIQUE** (the replay guard — a duplicate verify call hits a unique-violation before any credit is granted twice), `pack` (`single`\|`bundle_20`), `amount_inr`, `credits_granted`, `created_at`; index on `(user_email, created_at DESC)`. Both tables RLS: authenticated reads own rows only; all writes service-role only. |
| `0018_blog_seo.sql` | Additive + idempotent: `blog_posts.focus_keyword`, `meta_description` (CHECK ≤160), `image_alt`, `previous_slugs text[] default '{}'` + GIN index. Run manually in the Supabase SQL editor; until then the API degrades (SEO fields not stored, old slugs don't redirect). |
| `0016_subscription_amount_paid.sql` | Additive: `subscriptions.amount_paid_inr numeric` + `discount_pct integer` (what the buyer actually paid after the Diwali offer). Idempotent (`add column if not exists`). |
| `0017_artist_reviews.sql` | `public.artist_reviews` — home flip cards (`kind='showcase'`: track link/name, `cover_image_key`, genre, city, `video_key`/`video_content_type`/`video_duration_s`) and quote cards (`kind='quote'`: `artist_spotify_url`, `artist_image_key`, role) sharing `slug` (UNIQUE, `{artist}-tunefry-review`), `is_published`, `sort_order`, `review_text`, `rating` (1–5, nullable), `published_at`. Index `(kind, is_published, sort_order)`. RLS: anon/authenticated read published rows only; service-role writes. Idempotent. Until it is run, public `/reviews` returns `[]` and the home page shows its fallbacks. |
| `0022_withdrawn_baseline.sql` | `artist_balances.withdrawn_baseline NUMERIC(20,10) DEFAULT 0` — withdrawals from before the in-app payout list. Filled once as `total_withdrawn − Σ(paid requests)`, NULL where negative. Run manually; until then the old counter behaviour applies. |
| `0019_plan_pricing_and_offers.sql` | Additive + idempotent. `public.plan_pricing` (`plan` PK, `price_inr`, seeded with today's prices) and `public.pricing_offers` (`id`, `name`, `label`, `enabled`, `starts_at`/`ends_at` CHECK `ends_at > starts_at`, `prices jsonb` plan→offer price). RLS on, no policies — service-role only. Until it is run, `billing/pricing.py` falls back to the prices hardcoded in `billing/plans.py` and no offer. |

RLS summary:
- `subscriptions`: user reads own row; service-role writes only.
- `profiles`: user reads own row; service-role writes only.
- `song_stats` / `artist_balances` / `withdrawal_requests`: user reads own rows (by JWT email/uid); service-role writes only.
- `home_content`: public read; service-role write.
- `submissions`: service-role read/write only.
- `blog_posts`: authenticated reads own rows or any approved row; anon reads approved rows only; service-role writes only.
- `blog_publish_credits` / `blog_credit_purchases`: user reads own rows (by JWT email); service-role writes only.
- `artist_reviews`: anon/authenticated read published rows; service-role writes only.

## Cloudflare R2 file layout

```
{sanitized_artist}/{sanitized_release}_{upload_id}/cover_art.{ext}
{sanitized_artist}/{sanitized_release}_{upload_id}/audio.{ext}        # single
{sanitized_artist}/{sanitized_release}_{upload_id}/track_01.{ext}     # album (1-based, zero-padded)
{sanitized_artist}/{sanitized_release}/...                            # legacy (pre-2026-12) keys, no suffix — still valid
home/{filename}                                            # home CMS images
blog/{artist}-{title-words}-blog-{6hex}.webp               # Tunefry Daily images since 2026-12-16 (WebP only, SEO file name; older ones are blog/{uuid}.{jpg|png|webp})
reviews/{slug}.{mp4|webm|mov}                               # artist-review testimonial video (slug = {artist}-tunefry-review, SEO file name)
reviews/{slug}.jpg                                          # showcase card cover (copied from Spotify)
reviews/{slug}-spotify-profile.jpg                          # quote card artist photo (copied from Spotify)
```

- `upload_id` = `uuid4().hex[:8]`, generated **once per submission** in `_parse_form` (all of a submission's files share one folder), passed as `build_key(..., unique_id=...)`. Prevents a resubmit of the same title from sharing — or overwriting — an earlier submission's objects. `/media/presign` accepts an optional `upload_id` (else a fresh one per call).
- `sanitize_key_part()`: lowercases, strips special chars, collapses whitespace.
- Artist name comes from **JWT** (not request body) to prevent path traversal.
- Presigned PUT URLs expire in 1 hour; GET in 15 minutes.
- `r2_enabled` is false if any R2 env var is blank → submissions store filename
  strings instead (graceful degradation).

## Submission workflow

All submissions are `multipart/form-data`. `_parse_form()` does a two-pass parse:
1. Collect text fields, buffer files.
2. Upload files to R2; inject keys back into the data dict.

Fields `cover_art` → `cover_art_key`, `audio_file` → `audio_key`,
`audio_N` (album tracks) → `songs[N-1].audio_key`. Unknown files store
filename only. Data stored as JSONB in `submissions.data`.

On admin approval with `new_artist=true`, a row is inserted into
`new_artist_queue`; admin then saves Spotify + Apple Music links via
`PATCH /admin/new-artist-queue/{id}`, which also updates `profiles`.

**Form parity:** `NewSong.jsx` and `TransferSong.jsx` (frontend) must submit the
same field set; Transfer additionally sends `upc_code` / `isrc_code`. Both share
the `tunefryCustomLabelName` localStorage key for the `CUSTOM_LABEL` entitlement,
and store `yt_beat` / `explicit` / `yt_content_id` as lowercase `yes`/`no` and
genre under the `genre` key. Submission rows are **immutable JSONB** — data is
captured at submit time and never backfilled, so historical rows keep only the
fields that existed when they were created (they won't gain later-added fields).

**Album forms (`NewAlbum.jsx` / `TransferAlbum.jsx`) mirror the single-song
forms:** release dates are **album-level** — `original_release_date` /
`go_live_date` are sent as top-level form fields (one pair per album), NOT
per-track. There is **no per-track `duration`** (removed — was meaningless).
Per-track `mood` is a **single string** (`mood` key, matching NewSong), not the
old `moods` array. When a track's YouTube-beat toggle is "yes" a required
`yt_beat_link` URL is captured on that track (same as NewSong). `yt_beat` /
`yt_content_id` / `explicit` serialize to lowercase `yes`/`no` on both album
forms. Because rows are immutable, **old album rows** still carry the legacy
shape (per-track `duration`, per-track dates, `moods` array) — the admin viewer
(`SecretPanel.jsx`) keeps fallback reads (`track.mood ?? track.moods`,
`track.original_release_date || track.originalReleaseDate`) so they still render.

**Per-track artist shape (album forms, as of 2026-08-18):**
`songs[].main_artists[]` = `{name, spotify, apple_music, instagram}` — Instagram
is **main-artist-only** by design. `songs[].featured_artists[]` =
`{name, spotify, apple_music}` — Instagram is intentionally **omitted** for
featured artists (input hidden in both album forms; payload strips it; admin
viewer skips it even if a legacy row has it). The admin album-track renderer in
`SecretPanel.jsx` (inside the `k === 'songs'` branch) shows per-artist mini-
cards with these exact keys — not just names. Historical rows submitted before
this contract may have `main_artists[].instagram === undefined` and/or
`featured_artists[].instagram` present; both are handled gracefully by the
viewer's `filter((k) => a[k])` (empty-key skip) and the hard-coded featured
key list. **TransferAlbum previously had no UI inputs for the required album
dates** — fixed 2026-08-18 by mirroring NewAlbum's date-picker JSX into the
Step-01 Album Info form-grid.

**Admin plan display:** `list_submissions` overrides each row's stored
`user_plan` with the user's live plan (email → user_id → `subscriptions` join,
same source as `/admin/users`). The stored `submissions.user_plan` is a stale
JWT snapshot — it reads free after upgrades, or for everyone if the
access-token hook isn't stamping the plan claim.

## Env vars

See `.env.example`. All required for production:

| Var | Purpose |
|-----|---------|
| `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY` | Supabase access |
| `SUPABASE_JWT_SECRET` | Optional HS256 fallback; omit if on JWKS |
| `SUPABASE_HTTP_TIMEOUT` | Default 30s; covers slow GoTrue SMTP path |
| `OAUTH_CALLBACK_BASE_URL` | Backend base for auth redirect links |
| `FRONTEND_URL` | CORS + OAuth post-login redirect |
| `EXTRA_CORS_ORIGIN` | Comma-separated additional CORS origins |
| `COOKIE_SECURE`, `COOKIE_SAMESITE` | `true`/`strict` in production |
| `SESSION_SECRET` | Starlette session signing key |
| `RESEND_API_KEY`, `RESEND_FROM_EMAIL` | Transactional email |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Payment processing (live keys) |
| `PAYMENT_AMOUNT_DIVISOR` | `1` = full price; `100` = 1/100th for QA |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME` | R2 file storage |
| `R2_PUBLIC_BASE_URL` | Optional. Custom domain attached to the R2 bucket (e.g. `https://media.tunefry.com`). When set, artist-review media URLs point there (CDN); blank → `{OAUTH_CALLBACK_BASE_URL}/reviews/media/{key}` streaming proxy. Only keys are stored, so switching needs no data change |
| `ADMIN_SECRET` | `X-Admin-Secret` header value for `/admin/*` — use a strong random secret (≥32 chars), not a memorable password |
| `DEV_AUTH_ENABLED` | `true` to enable dev-only endpoints (default false → 404) |
| `OPENAI_API_KEY` | Tunefry Daily admin-triggered rewrite (`POST /admin/blog/rewrite`). Blank → `openai_enabled` false → 503. **Never paste a live key into chat/commits** — generate fresh via the OpenAI dashboard, set only as an env var. |
| `OPENAI_MODEL` | Default `gpt-4o-mini`; override to point the rewrite call at a different model |

Never commit real values. Rotate Razorpay keys via the dashboard if accidentally
exposed. `SERVICE_ROLE_KEY` is server-only — never ship to client.

## Gotchas / conventions

### FastAPI / Starlette
- **Starlette ≥1.x** — `templates.TemplateResponse(request, "name.html", {...})`
  (request FIRST). Old signature removed → 500.
- **Cookies on returned responses** — FastAPI does NOT merge the injected
  `response: Response` headers into a `Response`/`TemplateResponse` you return
  yourself. Call `set_session_cookies(returned_response, ...)` directly on the
  returned object. Bit us in password reset (recovery cookie silently dropped).
- Supabase OTP `type` for signup confirmation must be `"email"`, not `"signup"`
  (deprecated).

### Supabase
- Built-in email sender is capped at 2 emails/hour → always use Resend.
- `_apply_timeout` patches the GoTrue HTTP client after construction
  (ClientOptions doesn't expose auth-timeout).
- Sync SDK calls in signup/login run via `run_in_threadpool` to avoid blocking
  the async event loop.
- `admin.create_user` error messages are parsed with `_is_duplicate_email_error`
  — brittle but no other API surface for this.
- **Never use `.maybe_single()` on a query that can legitimately match zero
  rows.** It sets `Accept: application/vnd.pgrst.object+json`, and PostgREST
  returns **406** (not 200-with-null) for zero matches — the installed
  `postgrest-py` raises `APIError` on that instead of returning `None`. This
  bit `recompute_balance()`'s `artist_balances` lookup for any user with no
  pre-existing balance row (e.g. a referrer who never sold a song, credited
  for the first time via a referral) — the exception was silently swallowed
  by `credit_referral`'s try/except, leaving `available_balance` stale with
  no trace. Fixed by switching to the safe pattern already used in
  `get_balance()`: plain `.select(...).eq(...).limit(1).execute()` +
  manual `(res.data or [None])[0]` check, which never raises on zero rows.
  Two more latent instances of the same bug were fixed in
  `admin/router.py`'s song-stats PATCH/DELETE-by-id lookups (were returning
  a confusing 502 instead of the intended 404 for a missing row).
- **One shared `try/except: pass` around unrelated enrichment steps hides
  which one actually failed.** `list_withdrawals`'s profile backfill and
  live-plan join used to share a single try/except — a failure in either
  (e.g. the `profiles` fetch) silently skipped the other too, so the
  `snapshot.plan` live-join fix appeared to "not work" for every row with
  zero error signal. Fixed 2026-10-01 by giving each enrichment step its
  own try/except with `_log.warning(...)` on failure — a lesson for any
  future multi-step enrichment block in this file: isolate failure domains
  per step, don't share one blanket except.

### Payments
- **Plan prices + offers are admin-controlled (2026-12-20)** — `billing/pricing.py` is the single source of truth
  for what a plan costs *now*: `plan_pricing` (main price per plan) + `pricing_offers` (named events such as
  Diwali / Christmas with a per-plan offer price and a start/end window), both edited from the secret panel's
  **Plans & Offers** screen (`/admin/pricing*`). `plans.py` keeps only the built-in default `price_inr` (the fallback).
  `list_price_inr` / `offer_price_inr` / `offer_pct` / `offer_label` / `offer_ends_at` read the rows through a
  60s TTL cache (`invalidate()` after every admin write); the offer *window* is checked against the clock on
  every call, so scheduled offers start/stop on time regardless of cache age. **Reads never raise**: a DB error
  or missing table serves the last good snapshot, else the built-in prices with no offer. Overlapping events →
  latest `starts_at` wins; an offer price not strictly below the main price is ignored at read time too (e.g.
  after the main price is edited down). `payment.amount_paise` charges `offer_price_inr`; `verify_payment`
  rejects an order whose Razorpay `amount` != `amount_paise(plan)` (so an order created before an offer ended is
  rejected after it ends — the buyer just retries). `GET /billing/plans` returns `price_inr` (main),
  `offer_price_inr`, `offer_pct`, `offer_label`, `offer_ends_at`, and is what **every** pricing surface renders —
  the frontend has no price constants of its own beyond a fallback catalogue, which is what fixed the
  2026-12-20 incident (frontend showed ₹6,999 while the backend charged the ₹6,299 offer: the offer was a
  hardcoded flag in each repo and the two drifted). `subscriptions.amount_paid_inr`/`discount_pct` (migration
  0016, must be run manually; `assign_plan` degrades without it) record what was paid; referral commission
  (`credit_referral(amount_paid_inr=...)`) and `/admin/purchases` revenue use the paid amount, falling back
  to the built-in list price for admin grants/legacy rows (deliberately NOT the live price, so editing a price
  never rewrites past revenue). Extra-artist price (₹1,260, Label plan) is still a constant in the frontend
  `Checkout.jsx`. Frontend: `src/lib/usePricing.js` (hook), `applyPricing`/`priceFor` in `src/data/plans.jsx`,
  `src/pages/admin/PricingView.jsx`; `/` and `/pricing` are server-rendered per request with the catalogue in
  `__INITIAL_DATA__` (`/pricing` is no longer prerendered and has its own `vercel.json` rewrite), while
  `/checkout` and `/plan` show a placeholder and keep the pay buttons disabled until prices load.
- Amount is derived server-side from `pricing.py` (DB price + live offer) — never trust the client.
- `PAYMENT_AMOUNT_DIVISOR=100` → ₹14.99 charged as ₹0.15 for QA.
- Replay protection: payment_id tracked to prevent duplicate plan grants.
- Uses httpx instead of the official Razorpay SDK (avoids setuptools issues on
  python:3.12-slim).

### Admin bulk Excel import (`POST /admin/song-stats/import`)
- `openpyxl>=3.1` is a direct app dependency (`requirements.txt`), not just a
  `migration/`-only tool — the endpoint loads `.xlsx` in-memory
  (`load_workbook(BytesIO(...), read_only=True, data_only=True)`), never
  writes a temp file.
- `app/modules/admin/router.py` imports `normalize_platform` from
  `migration.platform_map` directly — that module is pure stdlib with no
  env/dotenv/Supabase side effects, so importing it from `app/` is safe. This
  is the one place the app package reaches into `migration/`; keep
  `platform_map.py` free of side effects if it's ever touched.
- Zero AI/LLM calls anywhere in this path — pure deterministic column
  parsing/matching (`_parse_import_rows`), by explicit design.

### Code style
- `from __future__ import annotations` at the top of every module.
- Full type hints throughout.
- Small focused modules per bounded context (modular monolith, microservices-ready).
- Graceful degradation for missing DB tables/columns (fall back to defaults,
  not 500s) — enables partial feature deployment.
- Comments only when the WHY is non-obvious (existing codebase convention).

## One-time Supabase setup (manual)

1. Run each SQL file in `supabase/migrations/` via the Supabase SQL editor.
   Order matters: 0001 → 0002 → both 0003 files (either order) → 0004 → 0005.
   Note there are **two files prefixed `0003_`** — run both.
2. Enable the **custom access-token hook**:
   Auth → Hooks → JWT Claims Customization →
   `public.custom_access_token_hook`.
   Without this, all users fall back to Free plan.
3. Add backend and frontend URLs to the **Redirect Allow List** in
   Auth → URL Configuration.
4. Verify the Resend sender domain in the Resend dashboard; set
   `RESEND_FROM_EMAIL` to a verified address.

## Legacy data migration (`migration/`)

One-time scripts to import artists + releases from the legacy SQL Server dump
(`*.sql` SSMS export, UTF-16 with BOM).

### Scripts

| Script | Purpose |
|--------|---------|
| `migrate_users.py` | Creates Supabase auth users + `profiles` + `subscriptions` rows from legacy `Users`/`PaymentDetails` tables |
| `migrate_releases.py` | Inserts `submissions` rows from legacy `ReleaseDetails` table; requires users already present |
| `fix_migrated_status.py` | One-time corrector: sets migrated rows to `declined` where `IsActive=0`; idempotent |
| `ingest_streams.py` | **Historically frozen** — one-time ingest of legacy `dbo.MusicStreams` (SQL dump). Do NOT re-run: it rewrites `total_withdrawn` from its own view (tunefry + WithdrawalHistory + paid requests) and would corrupt `withdrawn_baseline.json`'s invariants. See invariants below. |
| `ingest_royalty_report.py` | **Monthly** ingest of the DSP-consolidated Excel report (`Combined_All` sheet). USD → INR via `fx_rates.json`. Period-replace strategy: deletes existing `song_stats` for covered months (per matched user) then re-inserts — fully idempotent. Recomputes `artist_balances` from full song_stats table + `withdrawn_baseline.json` + current paid/pending. Default is **dry-run**; requires `--live` to write. Full runbook: [`MONTHLY_ROYALTY_INGESTION.md`](migration/MONTHLY_ROYALTY_INGESTION.md). |
| `compute_withdrawn_baseline.py` | **One-time** capture of each artist's legacy withdrawn (tunefry + WithdrawalHistory) into `withdrawn_baseline.json`. Uses `processed_at ≤ artist_balances.last_updated + 1 min` to identify paid requests already reflected in `total_withdrawn`; refuses to write on deficit rows without `--force`. Read-only against Supabase. |
| `platform_map.py` | Shared normalization for both ingest scripts. `raw source_platform` → `(canonical_name, platform_group)`. **Group must be one of** `Spotify`, `Apple Music`, `YouTube`, `Facebook`, `Amazon`, `JioSaavn`, `Gaana`, `TikTok`, `Other` — the frontend Stats > Platform chart groups on this exact set. |
| `legacy_artist_stats.py` | **Read-only, standalone** — no Supabase/env dependency. Given `--artist "<name>"` (+ optional `--month`/`--year` pair, `--user-id` to disambiguate, `--json`), parses `dbo.Users` / `dbo.MusicStreams` / `dbo.WithdrawalHistory` straight from the raw dump and reports combined all-platform stats, per-song breakdown, monthly breakdown, and **remaining available balance** = `Σ(Revenue − RedeemedAmount)` over the matched rows — a derivation not exposed anywhere else, since `RedeemedAmount` is a per-row withdrawal-allocation marker, not `round(Revenue, 2)`. Join key `Users`→`MusicStreams.ArtistName` is ambiguous (tries `Username`/`FullName`/`ArtistName` against actual distinct values in `MusicStreams`); on multiple `Users` matches it lists candidates and exits rather than guessing. Invoked via the `/legacy-artist-stats` skill (`.claude/skills/legacy-artist-stats/SKILL.md`). |
| `generate_legacy_user_reports.py` | **Read-only, standalone** — batch version of `legacy_artist_stats.py`'s math across every `dbo.Users` row from the raw dump (not `Royalty_Report.xlsx`). Groups **user-wise, not label-wise**: builds a `name→UserID` map from every user's `ArtistName`/`Username`/`FullName`, then merges every matched `MusicStreams.ArtistName` spelling variant into that one account's totals (a name matching 2+ accounts is routed to an `Unmatched_Names` sheet, never guessed). Every `Users` row gets a sheet, even all-zero. Output always shows **Total Income** and **Remaining Balance** (`= income − redeemed`) as separate columns since they diverge for any account with a prior withdrawal — unlike `generate_artist_reports.py`, which has no withdrawal logic. Default output: `Desktop\tunefry reports\feb-april patched\Legacy_All_Users_Report.xlsx`. Invoked via the same `/legacy-artist-stats` skill (Tool C). |
| `extract_all_withdrawals.py` | **Read-only, standalone** — flat, fleet-wide withdrawal audit. Unlike `generate_legacy_user_reports.py` (per-account sheets), this emits ONE row per `dbo.WithdrawalHistory` transaction across every account, joined to `dbo.Users` for identity (`Username`/`FullName`/`Email`/`ArtistName`) — no merging across an account's multiple `ArtistName` pseudonyms, each row keeps the raw joined name as-is. Unmatched `UserId`s are kept (flagged, never dropped). Adds a normalized `status_group` (`Completed`/`Pending`/`Other (<raw>)`) since `WithdrawalHistory.Status` has no fixed enum in this codebase; prints distinct raw values seen every run. Default output: `Desktop\tunefry reports\All_Withdrawals_Report.xlsx` — sensitive (emails + exact amounts), never commit it. |
| `merge_artist_legacy_reports.py` | **Read-only, standalone** — merges `Artist_Reports_v5.xlsx` (2026 DSP data, artist-name-grouped) with `Legacy_All_Users_Report.xlsx` (legacy-only, user-wise) via legacy `UserID`, falling back to name matching. Produces `Combined_Artist_Legacy_Report.xlsx`: a `Summary` sheet with `Combined Total Balance (INR)` (= Legacy Total Income + Feb-Apr 2026 Royalty) and `Combined Remaining Balance (INR)` (= Legacy Remaining Balance + Feb-Apr 2026 Royalty, i.e. assumes nothing withdrawn against the new period), plus `Unmatched_V5_Artists` (2026-only, no legacy match) and `Legacy_Only_Users` (legacy-only, no 2026 data) sheets. Never touches Supabase or the raw SQL dump. |
| `apply_combined_legacy_balances.py` | **One-time, live-write** — pushes `Combined_Artist_Legacy_Report.xlsx` (all three sheets: `Summary`, `Unmatched_V5_Artists`, `Legacy_Only_Users`) into `public.artist_balances`, keyed by email (case-insensitive match against `auth.users`). For every matched row: `total_earned` = that sheet's total-balance column, `available_balance` = that sheet's remaining-balance column, `total_withdrawn` = derived `max(0, total_earned − available_balance)` (none of the sheets carry a withdrawn figure). Cross-sheet duplicate emails resolved by priority `Summary` > `Unmatched_V5_Artists` > `Legacy_Only_Users`. This is an **unconditional overwrite** of live balances — it does not check for `song_stats`/`withdrawal_requests` activity newer than the report's Feb-Apr 2026 cutoff, so any later monthly-ingest earnings or withdrawals for a matched user are replaced by the report's numbers. Dry-run is the default; `--live` required to write, and a live run first dumps every about-to-be-overwritten row to `backup_artist_balances_<ts>.csv` for manual reversal. Unmatched-email rows always logged to `unmatched_combined_balances_<ts>.csv`. |
| `replace_song_stats_with_combined_legacy.py` | **SUPERSEDED — do not re-run.** One-time attempt to fix "Total Earning" (see gotcha below) by deleting ALL `song_stats` rows per matched user and inserting a single lump `"Legacy Import"` row. Replaced real per-song data with a flat line, which was rejected once seen live. Kept for history only; use `rebuild_song_stats_from_artist_sheets.py` instead. |
| `rebuild_song_stats_from_artist_sheets.py` | **One-time, live-write** — the corrected fix. `Combined_Artist_Legacy_Report.xlsx` has 777 individual per-artist sheets (one per `Summary`-matched artist) each with a real `SONG BREAKDOWN` section (song, streams, income per `Legacy`/`Feb-Apr 2026` period) that sums exactly to that artist's combined total — this is the actual per-song ground truth, missed in the first pass. Merges ALL of an email's sheets together first (many accounts own 2+ artist-name sheets — label-style accounts with multiple pseudonyms; keying by email naively drops all but the last sheet, a bug caught via dry-run before any live write). Inserts real per-song rows for the ~411 emails with an individual sheet (`period_month`/`period_year` = the most recent real month in that period bucket, since the source doesn't join song-to-month); the ~1910 users who only ever appeared in `Legacy_Only_Users` (no individual sheet exists for them at all) get one honestly-labeled aggregate row, since no per-song data exists for them anywhere in the file. Backs up existing rows first, same as its predecessor. Full runbook + exact numbers + the correction history: [`LEGACY_BALANCE_CONSOLIDATION_2026-09.md`](migration/LEGACY_BALANCE_CONSOLIDATION_2026-09.md). |

### Key invariants

- **Multiline robustness** — both scripts use `iter_insert_statements()` (defined in
  `migrate_releases.py`, imported by `migrate_users.py`) to accumulate physical SQL lines
  until the quote count is even and the row ends with `)`. Fixes SSMS exports where a
  free-text field (bio, error message) contains a literal newline that splits the row.
- **`migrate_users.py` is create-only by default** — existing emails are skipped entirely
  (no profile/sub upsert). Pass `--update-existing` to re-upsert; this clobbers any
  post-migration user edits and is **production-dangerous**.
- **`migrate_releases.py` is idempotent** — pre-fetches the set of
  `data->>legacy_release_id` from existing migrated rows, skips any `ReleaseID` already
  present. Safe to re-run; will only insert new releases.
- **Status derivation** — `IsActive='0'` → `declined`; else `approved`. The `error` field
  from legacy `ReleaseDetails` is preserved in `admin_note` for declined rows.
- **`plan_confirmed`** — set to `True` for any paid plan subscription row written by
  `migrate_users.py`; required for the app to surface non-free plans.

### `ingest_royalty_report.py` invariants (earnings — money-critical, active monthly script)

- **Attribution (6-tier priority)** — (1) Legacy ISRC map (`migration/legacy_map.json`); (2) **Supabase ISRC-only** — an ISRC that unambiguously belongs to a single Supabase submission owner (derived from `isrc_to_sub` with a >1-email drop); (3) Supabase (email, ISRC) → submission_id match (requires artist candidate to resolve first); (4) normalized `artist` / `sub_label` → email from `public.profiles.artist_name` + `auth.users.user_metadata` + legacy name maps (`legacy_map.json` artist_name / full_name / username); (5) Legacy `(artist‖title)` fallback from `legacy_map.json`; (6) **Supabase title-only** — the report's normalized song title unambiguously belongs to a single Supabase submission owner (derived from `title_to_sub` with a >1-email drop). Multi-artist rows (double-space, comma, "feat"/"ft"/"x"/"&"/"and") are split into candidates. Names/ISRCs/titles mapping to more than one email are **dropped** (never guess). Every run prints per-tier row counts + INR + distinct users so the operator can review new-tier attributions before `--live`. Unmatched artists → `unmatched_YYYYMMDD_HHMM.csv` next to the workbook (columns: `artist, sub_label, row_count, total_royalty_usd, total_royalty_inr, total_streams` — sorted by INR in INR-workbook mode, by USD otherwise).
- **`submission_id` linkage** — (email, ISRC) map from `submissions.data->>isrc` / `data->>isrc_code` / `data->'songs'[N]->>isrc`. Fallback: (email, normalized song_title). If neither matches, `submission_id` is NULL and the per-song modal shows empty for that song.
- **Workbook format auto-detected** — script checks for `royalty_inr` column in the first 100 rows. If present: **INR workbook** (`Royalty_Reports_*_INR.xlsx`) — uses `royalty_inr` directly, no FX applied, FX guard skipped. If absent: **USD workbook** (`Royalty_Detail_Reports_*.xlsx`) — uses `royalty` column × `fx_rates.json["YYYY-MM"]`; script **refuses to run** if any period lacks an FX entry. Plan royalty % is NOT applied in either mode.
- **Apple Music INR CSV (`--csv PATH`)** — Optional supplementary source. Columns: `item_artist`, `song_name`, `total` (streams), `royality` (net INR — no FX applied). Platform fixed to `Apple Music`. Period auto-detected from `_MM_YYYY_` filename pattern; override with `--csv-period YYYY-MM`. CSV data **fully replaces** xlsx Apple Music rows for the same period (prevents double-counting).
- **Reconciliation cap (`--expected-net AMOUNT`)** — After aggregation the script checks `total_to_write_inr ≤ expected_net`. If breached: **aborts before any live write**. In dry-run: warns. Also accepts `--expected-gross` for an informational diff.
- **`Dispute Resolution` rows are EXCLUDED** — `adjustment_type == "Dispute Resolution"` rows skipped entirely.
- **`song_stats.period_month` MUST be the full English month name** (`"February"`, not `"02"` or `"Feb"`) — required by the frontend `_MONTH_ORDER` chart map in `app/modules/earnings/service.py`.
- **`platform_group` MUST match the frontend's exact set** (see `platform_map.py`). Facebook / Meta → `Facebook` (so Overview UGC toggle works). Snap → `Other`.
- **Period-replace write strategy** — for each user with rows in the file, `DELETE` existing `song_stats` for covered (period_month, period_year) tuples, then INSERT fresh rows. Fully idempotent. Older periods never touched. If `--csv` covers a period not in xlsx, a platform-scoped delete (`platform='Apple Music'`) runs instead.
- **Balance formula** — `total_withdrawn = withdrawn_baseline.json[email] + Σ(withdrawal_requests.paid)`; `available_balance = max(0, total_earned − total_withdrawn − Σ(pending))`. `total_earned` recomputed from the FULL `song_stats` table each run, plus `Σ(balance_adjustments.amount)` for that email (migration 0012 — manual admin credits/debits, so they survive this monthly recompute the same way a `song_stats` row would; note `referral_earnings` is NOT folded in here — see the `recompute_balance()`-vs-this-script inconsistency called out where that function lives in `earnings/service.py`, pre-existing and out of scope for the balance-adjustments feature).
- **`withdrawn_baseline.json` is IMMUTABLE** — one-time snapshot of each artist's legacy withdrawn. If regenerated after live runs, double-counts paid requests. If lost: restore from git, do NOT regenerate.
- **Dry-run is the default** — `--live` flag required for actual writes. Every run produces `unmatched_*.csv` regardless of mode.

### `ingest_streams.py` invariants (historically frozen — do NOT re-run)

- **Attribution** — a `MusicStreams` row maps to a user via `(ArtistName, Song)` →
  `ReleaseDetails.(Artist, Song|SongTitle)` → `ReleaseID` → the migrated `submissions`
  row (`data->>legacy_release_id`) → `user_email` + `submission_id`. Fallback:
  `ArtistName` → `Users.ArtistName` → `Email` (no `submission_id`). Unmatched rows are
  counted and skipped (never guessed).
- **`IsDeleted=1` rows are EXCLUDED** from earnings (soft-deleted); only `0`/NULL count.
- **Revenue is full-precision** — summed from the `Decimal(18,10)` `Revenue` column into
  `NUMERIC(20,10)`; `RedeemedAmount` is ignored for totals. `MusicStreams.Revenue` is the
  artist-payable net — plan royalty % is **not** re-applied.
- **`platform_group`** collapses the messy platform variants into majors (Spotify, Apple
  Music, YouTube, Facebook/Meta, Amazon, JioSaavn, Gaana, TikTok); everything else →
  `Other`. The negative-revenue rows on pseudo-platform `tunefry` are prior redemptions:
  excluded from `song_stats`, counted as withdrawn.
- **Balance** — `available_balance = total_earned − total_withdrawn − pending`, where
  `total_withdrawn` = tunefry adjustments + `WithdrawalHistory` (Completed) + Supabase
  `withdrawal_requests` (paid), and `pending` = Supabase requests still `pending`. So a
  re-run never resurrects a balance a user already requested. Never goes negative.
- **Withdrawal amount is server-derived** (= full `available_balance`, must be ≥ ₹1500);
  requesting zeroes the balance. Admin `Delete` on an unpaid request credits it back.

### Production safety

Running `migrate_users.py` (even with the create-only default) against live production
**will create new auth users** in Supabase if any new emails are in the dump. Re-running
it with `--update-existing` overwrote ~1,726 subscriptions + 1,727 profiles in one
incident (no backup on free Supabase plan). Always dry-run first:
```bash
python migration/migrate_users.py "<dump.sql>" --dry-run
python migration/migrate_releases.py "<dump.sql>" --dry-run
# ingest_streams.py is FROZEN — do NOT re-run. Historical only.
# Monthly earnings ingest — dry-run is the default:
python migration/ingest_royalty_report.py "migration/reports/YYYY-MM.xlsx" \
    --fx-rates migration/fx_rates.json \
    --csv "migration/reports/applemusic_process_MM_YYYY_detail_report.csv" \
    --expected-net 126361.52
# Add --live once dry-run is reviewed. Full runbook:
#   migration/MONTHLY_ROYALTY_INGESTION.md
```

## Deploy

**Git remotes (both repos live under the `tunefry-dotcom` GitHub org, not a personal account):**

| Repo | Local path | `origin` |
|---|---|---|
| Backend | `C:\Users\ViditVaibhav\Desktop\tunefry backend\backend1` | https://github.com/tunefry-dotcom/backend1.git |
| Frontend | `C:\Users\ViditVaibhav\Desktop\tunefry frontend\TUNEFRY-FRONTEND` | https://github.com/tunefry-dotcom/TUNEFRY-FRONTEND.git |

Both deploy from `main`. Push the backend before the frontend when a change spans both.
Push auth comes from Git Credential Manager on this machine. A `403 Permission to tunefry-dotcom/<repo>.git denied to <user>` means the **signed-in GitHub account** lacks Write on that repo, not that the remote is wrong. Fix it by granting that account Write, or clear the saved login (`printf "protocol=https\nhost=github.com\n\n" | git credential reject`) and sign in as an account that has access.

- **Backend**: `Dockerfile` + `render.yaml` → Render web service. Push to
  `main` → auto-deploy. All secrets set in Render dashboard.
- **Frontend**: Vercel; all routes rewrite to `index.html` (SPA). Backend base
  URL hardcoded in `src/lib/` files.
- Health check endpoint: `GET /health` (Render ping).
- `SESSION_SECRET` should be auto-generated by Render (not committed).

## Claude Code hooks (`.claude/`)

Hooks wired in `.claude/settings.json` that fire automatically during Claude Code sessions.
**Local-only since 2026-12-25:** `.claude/*.sh` and `.claude/settings*.json` are gitignored and were
untracked — a fresh clone has no hooks; copy them in by hand. `.claude/skills/` stays tracked.

| Hook | File | Fires on | What it does |
|------|------|----------|-------------|
| PreToolUse | `pre-safety-hook.sh` | Every `Bash` + every `Edit`/`Write` (90 s cooldown) | Emits production-safety reminder. **Always** fires on `git push` (push = Render deploy) and on dangerous Bash patterns (Supabase writes, migration scripts). |
| PreToolUse | `plan-mode-hook.sh` | `EnterPlanMode` | Injects a senior-SDE/architect review protocol; Claude must output a `PLAN SCORE: XX/100` (re-scoring until ≥85) before calling `ExitPlanMode`. |
| PreToolUse | `dep-guard-hook.sh` | `Bash` running `git commit`/`git push` | Blocks (via `permissionDecision: ask`) when staged dependency files (`requirements*.txt`, `pyproject.toml`, etc.) touch a critical package (fastapi, starlette, supabase, gotrue, postgrest, boto3, httpx, pyjwt/python-jose, pydantic, uvicorn) — surfaces the exact diff lines before approval. |
| PreToolUse | `push-gate-hook.sh` | `Bash` running `git push` | Always requires explicit approval before push. If `DIAL_API_KEY` env var is set, calls EPAM Dial AI to classify the push HIGH/LOW stakes and summarize it; otherwise fail-opens to a neutral LOW classification (no hardcoded secret in the script — this file is git-tracked). Any `supabase/migrations/*.sql` file in the push forces HIGH stakes (manual-run migrations, not auto-applied). |
| PreToolUse | `frontend-integration-hook.sh` | `Edit`/`Write` on a path containing `tunefry frontend` | Reminds about this repo's actual frontend conventions (service modules in `src/lib/*.js`, `API_BASE` from `src/lib/config.js`, cookie-based `credentials: include`, `AuthContext.jsx`, `PlanGate`) before editing sibling-repo frontend files. |
| PreToolUse | `frontend-design-hook.sh` | `Edit`/`Write` on `.jsx`/`.css` under a path containing `tunefry frontend` | Design-quality checklist (bold aesthetic direction, no AI-slop defaults, distinctive typography) — companion to `frontend-integration-hook.sh`. |
| PostToolUse | `review-hook.sh` | Every `Edit`/`Write` | **Phase 3 (CLAUDE.md sync) always fires.** Phases 0–2 (full review + scoring) have a 30 s cooldown to avoid spam on rapid multi-file edits — during cooldown a lightweight Phase 3-only reminder is emitted instead. Skips plan files (`.claude/plans/*`) entirely — without writing the cooldown timestamp — since `plan-review-hook.sh` owns those. |
| PostToolUse | `post-data-safety-hook.sh` | Every `Edit`/`Write` (no cooldown) | Targeted safety checklist based on file type: migration SQL → idempotency/blast-radius; dependency files → no-downgrade guard; app source → regression/contract check. |
| PostToolUse | `plan-review-hook.sh` | `Edit`/`Write` on files under `.claude/plans/` | Injects a 5-dimension (architecture/failure-mode/security/performance/maintainability) `PLAN SCORE: XX/100` protocol Claude must satisfy (re-scoring until ≥85) before calling `ExitPlanMode` — works whether plan mode was entered via the `EnterPlanMode` tool or pre-activated from outside. |

**Key gotcha**: hooks run via `bash`, so they require Git Bash on Windows (already present). The cooldown files live in `/tmp/` — they reset on reboot or WSL restart, which is fine (just means the first edit after restart always triggers the full reminder).

**`push-gate-hook.sh` / `dep-guard-hook.sh` / `plan-mode-hook.sh` / `frontend-*-hook.sh` ported from the SCDM project (2026-09-01)** — adapted for this repo's stack (FastAPI/Supabase/R2, not Alembic/Celery) and this repo's sibling-repo frontend layout (`tunefry frontend`, not a `frontend/` subfolder). The original SCDM `push-gate-hook.sh` had a live EPAM Dial API key hardcoded; this repo's copy never hardcodes it — `push-gate-hook.sh` reads `DIAL_API_KEY` from the environment, and additionally sources `.claude/push-gate.local.sh` if present (gitignored — see `.gitignore`) to set it. The actual key lives only in that local file, never in a git-tracked one. Without any key configured, the hook still gates every push behind approval, just without the AI-generated stakes summary.

**`plan-review-hook.sh` / `review-hook.sh` plan-file exclusion ported from the SCDM project (2026-09-02)** — SCDM split plan-file scoring out of its general `review-hook.sh` into a dedicated hook so plan `PLAN SCORE` protocol doesn't get diluted by the generic implementation-review prompt, and so plan-file writes don't burn `review-hook.sh`'s 30 s cooldown slot (which would suppress the next real code-file review). Ported as-is; this repo doesn't currently write plan files to `.claude/plans/` by convention, but the hook is dormant-safe (no-ops for every other path).
