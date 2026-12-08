# No Context Bureau – approved-queue Reels publisher

Publishes one approved "form" Reel per day to **@nocontextbureau** through the official
Instagram API (Instagram API with Instagram Login). Runs on GitHub Actions: no browser,
no login sessions, no file picker, and the computer does not need to be on.

```
queue/queue.json (approved items) ──► GitHub Actions 19:07 TR daily
   ──► render/reel.py renders the Reel (7 s, 1080x1920, H.264/AAC, bundled DejaVu fonts)
   ──► commit media/<id>/ ──► public raw URL
   ──► POST /{ig-user-id}/media (REELS) ──► poll status ──► POST /media_publish
   ──► state/state.json records every step
```

## Safety rules (enforced in `publisher/main.py`, covered by `tests/`)

| Rule | Behaviour |
|---|---|
| Approval | Only items with `"status": "approved"` and `approved_at` are published |
| Schedule | Asset items (`"kind": "asset"`, files in `assets/<id>/`) only after their `scheduled_at`; Bureau form Reels from 22:00 Istanbul |
| Rate | One item per run, one form Reel per Europe/Istanbul day, max 3 publications per day |
| Identity | Token must belong to `IG_USER_ID` / `IG_USERNAME` or nothing is written |
| Interrupted container creation | Retried (a container alone never publishes) |
| Container ERROR/EXPIRED | Recreated once, then the run stops for review |
| Uncertain publish (`publishing`) | Container status is checked; never re-published blindly |
| Engagement | No likes, follows or comments are automated |

## One-time setup (account owner)

1. **Instagram account** must be Professional (Creator or Business). @nocontextbureau already has Insights, so it is.
2. **Meta app**: on developers.facebook.com create an app, add the product **Instagram** → *API setup with Instagram login*.
   Add @nocontextbureau as the Instagram tester/owner, then **Generate token** with
   `instagram_business_basic` and `instagram_business_content_publish`. Note the Instagram user ID shown there.
3. **GitHub repository** (public, because Instagram downloads the video from a public URL):
   push this folder to it.
4. **Repository settings → Secrets and variables → Actions**
   - Secret `IG_ACCESS_TOKEN` = the long-lived token
   - Variable `IG_USER_ID` = the Instagram user ID
   - Variable `IG_USERNAME` = `nocontextbureau`
   - Secret `GH_SECRETS_TOKEN` = fine-grained personal access token for this repo only, permission *Secrets: Read and write*
     (lets the refresh workflow store the renewed token)
5. **Actions → Publish approved Reel → Run workflow → mode `status`** must print `Account OK`.
6. Optional: run mode `preview` and download the artifact to see the next Reel.

## Daily operation

- Approving content = changing `status` to `approved` and setting `approved_at` in `queue/queue.json`.
- Finished posts/Reels: put `image.jpg` (IMAGE) or `reel.mp4` + `cover.jpg` (REELS) in `assets/<id>/` and add an item
  with `"kind": "asset"`, `media_type`, `scheduled_at` (ISO with +03:00) and `caption`. The workflow runs hourly.
- The token is refreshed automatically on the 10th and 25th of each month (needs `GH_SECRETS_TOKEN`).
- If a run prints `STOPPED FOR REVIEW`, check Instagram before re-running.

## Local commands

```bash
python -m unittest discover -s tests -t .      # tests (offline + one real render, needs ffmpeg)
python render/reel.py NCB-005                    # render a queue item into preview/NCB-005/
python publisher/main.py preview                 # render the next approved item
```

Fonts: DejaVu Sans Bold / DejaVu Sans Mono Bold (`fonts/LICENSE_DEJAVU`, free license).
