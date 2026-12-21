# Reading Framework

A personal, mobile-first web app and CLI that turns Wikipedia articles, web pages, and local documents (`.md`, `.txt`, `.html`, `.pdf`) into structured narrative history mini-books using Gemini on Vertex AI.

## Why It Exists

Reading history across dozens of browser tabs, Wikipedia references, and PDFs gets fragmented quickly. Reading Framework collects your sources into a plain-file workspace, optionally discovers linked Wikipedia articles and readable references at zero AI cost, and runs a resumable multi-stage pipeline (`ingest -> outline -> chapters -> closing -> assemble`) to produce a cohesive 3–6 chapter mini-book you can read in a clean web reader (Light, Sepia, and Dark themes with saved reading progress).

## Requirements

- Python 3.11+
- For book generation: a Google Cloud project with Vertex AI enabled and Application Default Credentials (`gcloud auth application-default login` locally, or an attached GCE service account on a VM).
- Offline tests, the web UI, and source discovery work without Vertex AI credentials.

## Setup & Local Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Run the offline test suite (never calls Vertex AI):

```bash
pytest -v
```

To generate books, configure your GCP project ID either in `config.yaml` (`vertex_ai.project`) or via environment variable / `.env`:

```bash
export GOOGLE_CLOUD_PROJECT="your-gcp-project-id"
gcloud auth application-default login
```

Start the local web server on `http://127.0.0.1:8091/`:

```bash
reader serve
```

Other CLI commands:

```bash
reader build <slug>   # Generate or resume a mini-book from the CLI
reader usage          # Show today's, this month's, and all-time Vertex AI token & cost totals
```

## Example Usage

1. Run `reader serve` and open `http://127.0.0.1:8091/` in your browser.
2. Click **+ New Topic** and enter:
   - **Topic:** `Late Bronze Age Collapse`
   - **Wikipedia or web URLs:** `https://en.wikipedia.org/wiki/Late_Bronze_Age_collapse`
3. Click **Discover linked sources** to scan the Wikipedia page's *See also*, *References*, and *Sources* sections deterministically (no AI call). Check any related articles or archived PDFs you want included; print bibliography entries are saved automatically for the closing *Further Reading* section.
4. Optionally attach local `.md`, `.txt`, `.html`, or `.pdf` files, then click **Create & Generate**.
5. Chapters appear in the reader as they finish. If generation fails or hits the daily spend cap (`vertex_ai.daily_cost_cap_usd` in `config.yaml`), clicking **Resume** (or running `reader build <slug>`) skips already-written chapters and picks up where it stopped.

Generated books and cached sources are stored as plain files under `data/books/<slug>/`:

```text
data/books/late-bronze-age-collapse/
├── meta.json        # Topic metadata, source list, word count, cost
├── outline.json     # Planned chapter arc
├── job.json         # Latest generation stage/status
├── progress.json    # Saved chapter index and scroll position
├── sources/         # Cached extracted source text (src-01.md, ...)
├── chapters/        # Individual chapters (01.md, 02.md, ...)
├── closing.md       # Looking Back & Sources
└── book.md          # Full assembled mini-book in Markdown
```

AI calls and estimated costs are appended to `data/ai_calls.jsonl`.

## Configuration & Prompts

- `config.yaml` controls Vertex AI project/location, primary and fallback models, temperatures, thinking token budgets, per-1M-token pricing used for cost estimation, `daily_cost_cap_usd`, source size limits, and server port.
- All editorial prompts live in `prompts/` and are loaded at runtime:
  - `prompts/system_voice.md` — narrative voice and grounding rules
  - `prompts/outline.md` — mini-book chapter arc planner (JSON schema)
  - `prompts/chapter.md` — chapter prose writer (Markdown)
  - `prompts/closing.md` — closing reflection and source notes

## Optional: Self-Hosted VM Deployment (Tailscale)

The server always binds to `127.0.0.1` and is designed to sit behind `tailscale serve` (tailnet-only, not public Funnel). Whenever `BASE_URL` is non-local, the server refuses to start unless `READER_TAILSCALE_ALLOWED_LOGINS` is set, and every request validates `Host`, `Tailscale-User-Login`, `Origin`, and a per-process `X-Reader-Token` CSRF header.

1. Copy `.env.example` to `.env` and set `GOOGLE_CLOUD_PROJECT`, `BASE_URL` (e.g. `https://your-host.your-tailnet.ts.net:10000`), and `READER_TAILSCALE_ALLOWED_LOGINS` (find your login via `tailscale status --json`).
2. Deploy to a Debian/Ubuntu GCE VM with `gcloud`:
   ```bash
   VM_NAME=your-vm-name VM_ZONE=us-central1-a ./deploy/update.sh --env
   ```
3. Expose over your tailnet on the VM:
   ```bash
   sudo tailscale serve --bg --https=10000 http://127.0.0.1:8091
   ```

## Status & Limitations

- **Early personal project (`v0.1.0`):** Built for single-user use. Only one book generation runs at a time, and there is no multi-user account system beyond the Tailscale login allowlist.
- **Vertex AI only:** Uses `google-genai` with Vertex AI Application Default Credentials; direct Gemini Developer API key auth is not implemented.
- **Model configuration:** `config.yaml` defaults to `gemini-helium` (with `gemini-4-hydrogen` fallback). Update `vertex_ai.model`, `fallback_model`, and `prices` in `config.yaml` to match the Vertex AI Gemini models available in your project.
- **Plain-file storage:** All books, progress, and usage logs live in local JSON/Markdown files under `data/`. There is no database or built-in EPUB/PDF export (the full book is saved as Markdown in `book.md`).
- **Best-effort web extraction:** Generic HTML fetching uses Python's standard library `HTMLParser` and blocks loopback/private/metadata IPs. JavaScript-rendered pages and paywalled sites will not extract cleanly.

## License

MIT — see [LICENSE](LICENSE).
