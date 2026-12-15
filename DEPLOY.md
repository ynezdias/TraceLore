# Deploying TraceLore

The API runs on **Render** (Docker, free plan) and the web app on **Vercel**. Every secret is
an environment variable on the platform; none is in the repository. Only public GitHub
repositories can be opened: the API checks a repo is public before cloning, and the token
below can only read public repositories. Flask is cloned when the API starts.

Do the steps in this order. The API has to exist before the web app can point at it.

## 0. Before you start

- A **Gemini API key** (Google AI Studio). The free tier works.
- A **separate GitHub token for the server**, so you can revoke it without breaking your local
  setup. On github.com: **Settings → Developer settings → Personal access tokens →
  Fine-grained tokens → Generate new token**. Name it `tracelore-render`, pick an expiry, under
  **Repository access** choose **Public repositories (read-only)**, then **Generate token**
  and copy it.

Keep both somewhere safe until step 1. Don't paste them into a file in this repo.

## 1. API on Render

1. Go to <https://dashboard.render.com> and sign in with GitHub.
2. Click **New** → **Blueprint**.
3. Under **Connect a repository**, pick **ynezdias/TraceLore**. If it isn't listed, click
   **Configure GitHub App**, give Render access to that repository, and come back.
4. Render reads [render.yaml](render.yaml) and shows one service, **tracelore-api**. Give the
   Blueprint a name (for example `tracelore`).
5. Render asks for the three values marked `sync: false`:
   - `GEMINI_API_KEY`: your Gemini key.
   - `GITHUB_TOKEN`: the `tracelore-render` token from step 0.
   - `TRACELORE_CORS_ORIGINS`: `https://tracelore.vercel.app` for now. You'll replace it with
     the real Vercel URL in step 3.
6. Click **Apply** (or **Deploy Blueprint**). The first build takes a few minutes.
7. When the service shows **Live**, copy its URL from the top of the service page, for example
   `https://tracelore-api.onrender.com`.
8. Check it: open `https://<your-api-url>/api/health` in the browser. You should see
   `"ok": true`. Then open `https://<your-api-url>/api/repositories`. After a minute or so,
   `pallets/flask` shows `"status": "ready"`.
9. Check the daily limit counts the right address. In the `/api/health` page, find
   `"demo"`. `"recordings"` should be `1` (the demo button), and `"client_ip"` should be
   your own public IP address (search the web for "what is my IP" to compare). If it shows a
   different address, Render's proxies are counted wrong: under **tracelore-api →
   Environment**, set `TRACELORE_PROXY_HOPS` to `2`, click **Save and deploy**, and check
   again.

## 2. Web app on Vercel

1. Go to <https://vercel.com/new> and sign in with GitHub.
2. Under **Import Git Repository**, find **ynezdias/TraceLore** and click **Import**. If it
   isn't listed, click **Adjust GitHub App Permissions** and allow that repository.
3. **Root Directory**: click **Edit**, choose `frontend`, click **Continue**. The Framework
   Preset changes to **Next.js** by itself.
4. Open **Environment Variables** and add one:
   - Key `NEXT_PUBLIC_API_URL`, value your Render URL from step 1.7, with no trailing slash.
5. Click **Deploy**. When it finishes, copy the production URL from the project page, for
   example `https://tracelore.vercel.app` or `https://tracelore-<something>.vercel.app`.

`NEXT_PUBLIC_API_URL` is built into the page. If you change it later, redeploy: open
**Deployments**, click **⋯** on the latest one, then **Redeploy**.

## 3. Allow the web app to call the API

1. On Render, open **tracelore-api** → **Environment**.
2. Set `TRACELORE_CORS_ORIGINS` to the exact Vercel production URL from step 2.5: no trailing
   slash, `https://` included. To allow more than one URL, separate them with commas.
3. Click **Save, rebuild, and deploy** (or **Save and deploy**).

## 4. Try it

Open the Vercel URL and click the **Try a demo** button. The first request after a quiet period
can take about a minute: Render's free plan stops the API when it's idle and clones Flask
again when it starts. A demo line opens with its file and its answer right away, with claims,
evidence and the timeline, and a note that it is a recorded answer. Then select any other
lines in Flask for a live answer, which streams in step by step.

## Demo mode

- **The demo button is instant and uses no quota.** It is served from a recording of a real
  run, kept in `backend/tracelore/api/demos/`. The answer says it's a recording and when it was
  made. To record one again (it uses the model once):
  `cd backend && tracelore record-demo src/flask/ctx.py:498 --url https://github.com/pallets/flask --repo ~/flask --rev 49943b5a94`,
  then commit the file. A recording is only used for the same commit, lines and question.
  To add another demo, record its line the same way, check the answer, and add it to `DEMOS` in
  `frontend/src/components/RepoForm.tsx`. The `"recordings"` count in step 1.9 goes up by one.
- **Live answers are limited per visitor.** Each visitor (IP address) gets
  `TRACELORE_LIVE_ANSWERS_PER_DAY` live answers a day (5 in render.yaml; `0` turns the limit
  off). After that they still get the evidence, without a written answer, and a message
  saying live answers come back at midnight Pacific time. Counts are in memory, so a restart
  clears them.
- **When the Gemini quota runs out,** every answer is evidence-only with a message saying so,
  and the API stops calling Gemini until the quota resets at midnight Pacific.
  `/api/health` shows `"quota_used_up": true` meanwhile.

## Things to know

- **Anyone with the URL can use your Gemini quota**, up to 5 live answers each per day. The
  free tier's daily limit is small (a few dozen requests; a live answer takes 2 to 7),
  so a few visitors can use it up. The demo button keeps working when it's gone. Share the link
  with the people you want to try it.
- **Google may use free-tier prompts to improve its products.** That's why only public
  repositories are allowed. A paid key avoids this: set `TRACELORE_GEMINI_TIER=paid` on Render.
- **Nothing persists on the free plan.** Clones and the SQLite database live on the instance
  disk and reset on each deploy or restart. For persistence, add a Render Postgres database
  and set `DATABASE_URL` on the API.
- **Rotating a key.** Change the value under **tracelore-api → Environment** and save. To
  revoke the GitHub token, delete it on github.com under **Fine-grained tokens**.
- **Turning it off.** On Render, **tracelore-api → Settings → Suspend Web Service**. On Vercel,
  **Settings → Deployment Protection**, or delete the project.

## Settings in render.yaml

| Variable | Value | Why |
|---|---|---|
| `TRACELORE_PRELOAD_REPOS` | `https://github.com/pallets/flask` | Cloned at startup, so the demos open right away |
| `TRACELORE_MODEL` | `gemini-3.6-flash` | The answer model used in the README's live runs |
| `TRACELORE_GEMINI_TIER` | `free` | Costs are logged as paid-tier estimates either way |
| `TRACELORE_WORKERS` | `2` | Clones and investigations at once; the free plan has 512 MB of memory |
| `TRACELORE_LIVE_ANSWERS_PER_DAY` | `5` | Live answers per visitor per day; `0` means no limit |
| `TRACELORE_PROXY_HOPS` | `1` | Which `X-Forwarded-For` entry is the visitor (see step 1.9) |

To run the same stack on your machine instead, see `docker compose up --build` in the README.
