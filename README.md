# The ORIX Code â€” Working Code Bundle

Three files. No dependencies beyond the Python standard library. No Node,
no build step, no package manager.

This is the part of the book you can run.

```
blake3.py     Pure-Python BLAKE3 (unkeyed, 32-byte output)
cf_pages.py   Deploy any directory to Cloudflare Pages, no wrangler
watchdog.py   Keep a long-running service alive, without killing yourself
```

## Requirements

Python 3.9 or newer. That is the whole list.

For `cf_pages.py` you need a Cloudflare account and an API token:
dashboard â†’ My Profile â†’ API Tokens â†’ Create Token â†’ template
**"Edit Cloudflare Workers"**. Your account id is in the dashboard URL.

The free Pages tier has no credit system: unlimited deploys, 500 builds per
month, and Functions at 100k requests per day.

## Quick start

Deploy a folder of static files:

```bash
export CLOUDFLARE_ACCOUNT_ID=...
export CLOUDFLARE_API_TOKEN=...
python cf_pages.py ./public my-site
```

Or from code:

```python
import os, cf_pages

result = cf_pages.deploy(
    directory  = "./public",
    project    = "my-site",
    account_id = os.environ["CLOUDFLARE_ACCOUNT_ID"],
    token      = os.environ["CLOUDFLARE_API_TOKEN"],
)
print(result["url"], result["file_count"], "files")
```

With Pages Functions (Advanced Mode). The first module is the entry point and
must be called `_worker.js`:

```python
cf_pages.deploy(
    directory = "./public",
    project   = "my-site",
    account_id = ACCOUNT, token = TOKEN,
    worker_modules = [
        ("_worker.js", open("worker/_worker.js").read()),
        ("api.js",     open("worker/api.js").read()),
    ],
    redirects = "/old  /new  301\n",
)
```

## The one thing that will cost you an evening

Every asset is keyed by:

```
blake3( base64(file_contents) + file_extension ).hex()[:32]
```

Not SHA-256. Not a hash of the raw bytes â€” of the **base64 text**, with the
extension (no dot) appended, truncated to 32 hex characters.

A wrong key is **accepted by the API without any error**. The upload
succeeds, the hash confirmation succeeds, the deployment succeeds and reports
a positive file count. Then every asset 404s forever, because the lookup
derives the key independently. There is no error message to search for.

`cf_pages.asset_key()` does this correctly. If you reimplement it, verify
`blake3.py` against the official BLAKE3 test vectors first â€” a subtly wrong
hash function in this position produces exactly the silent 404 above, and you
will spend the evening blaming Cloudflare.

## What each file is for

**`blake3.py`** â€” BLAKE3 from the specification, about 200 lines: the mixing
function, seven rounds with the message permutation, chunk state, and the
parent chaining-value tree. Unkeyed, 32-byte output, which is all the Pages
use case needs. It is not fast; it hashes a few hundred small files per
deploy and the network dominates.

**`cf_pages.py`** â€” the four-stage Direct Upload:

| # | Endpoint | Auth |
|---|---|---|
| 1 | `POST /accounts/<acct>/pages/projects/<proj>/upload-token` | API token |
| 2 | `POST /pages/assets/upload` | JWT from stage 1 |
| 3 | `POST /pages/assets/upsert-hashes` | JWT from stage 1 |
| 4 | `POST /accounts/<acct>/pages/projects/<proj>/deployments` | API token |

Stages 2 and 3 take **no** `/accounts/<id>` prefix â€” the JWT already carries
the account scope. Put one there and you get a 404 that reads like the
endpoint does not exist.

**`watchdog.py`** â€” a supervisor with the three lessons baked in: the
liveness probe must be cheap, you wait for startup instead of guessing a
duration, and you kill by PID rather than by process name. The comments at
the top of the file explain what each one cost.

## Adapting it

`cf_pages.py` is deliberately free of any project specifics. The parts you
may want to change:

- `IGNORE_NAMES` / `IGNORE_DIRS` â€” mirrors wrangler's ignore list. Extend it
  rather than removing entries; anything left in becomes a public URL.
- `BATCH_FILES` â€” 500 assets per request. Wrangler's ceiling is 1000.
- `MAX_ASSET_BYTES` â€” 25 MB is the Pages per-file limit, not a choice.
- `poll_deployment(..., timeout=)` â€” raise it for very large sites.

`watchdog.py` needs three values set at the top: `HEALTH_URL`, `LAUNCH_CMD`
and `PID_FILE`. Your service must write `pid=<n>` into that PID file at
startup.

## Errors you may hit

| Symptom | Cause |
|---|---|
| Everything deploys, every asset 404s | Wrong asset key. See above. |
| 404 on stage 2 or 3 | You added the `/accounts/<id>` prefix. |
| Worker returns 500 on every request | The `_worker.bundle` part is missing the inner multipart Content-Type. |
| `deployment came back empty` | Manifest keys are missing their leading slash. |
| `asset too large for Pages` | A file exceeds 25 MB. Pages will not take it. |

## Verify before you trust it

```bash
python -c "import blake3; print(blake3.blake3_hex(b''))"
```

must print

```
af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262
```

That is the official BLAKE3 test vector for empty input. If it does not
match, stop and fix that before deploying anything.

## Attribution

`cf_pages.py` is an independent Python implementation of Cloudflare's Pages
Direct Upload flow. It contains no Cloudflare code. The protocol behaviour it
reproduces â€” the endpoint sequence, the asset key derivation, the worker
bundle format â€” was determined by reading Cloudflare's open-source
[`workers-sdk`](https://github.com/cloudflare/workers-sdk), which is published
under the **Apache License 2.0** (`LICENSE-APACHE` in that repository).

Short excerpts of that TypeScript source are quoted for reference here and in
the accompanying book, with attribution. Cloudflare's code remains under its
own license.

BLAKE3 is a public specification. `blake3.py` is an independent implementation
of it, verified against the BLAKE3 team's official test vectors.

## License

**The code in this bundle is MIT licensed.** Use it, change it, ship it,
publish it, sell what you build with it. See `LICENSE`.

The only condition is the usual one: keep the copyright notice.

**The book is not.** "The ORIX Code" is a separate work under its own terms.
The code being free does not make the book free.

Why this split: the code solves a problem you would otherwise spend an evening
on, and it is more useful to everyone if it spreads. The book is the part
nobody else can write â€” what breaks, and why.

---
