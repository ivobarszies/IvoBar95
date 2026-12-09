# ivobar95 Mobile Screencapture + Narration

Python tool that:

1. Visits **https://ivobar95.netlify.app** and all linked Netlify domains discovered in `href` attributes.
2. Takes high-fidelity **full-page screenshots** at **Moto G9 Power** resolution (720 × 1640) using headless Chromium after assets have fully loaded.
3. Stitches the screenshots into one **continuous (single-page) PDF**.
4. Extracts all visible text from `<p>` blocks (skips image captions / `figcaption`) and generates a professional **AI voice-over MP3**.
5. Uploads both files to MEGA automatically.

Narration is **automatically skipped** for any domain whose hostname contains:
- `art`
- `infinityessentials`
- `source`

## Requirements

- Python 3.10+
- ~300 MB free disk (for Chromium)

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## Usage

```bash
python screenshot_and_narrate.py
```

Outputs appear in the `output/` folder:

| File | Description |
|------|-------------|
| `output/ivobar95_sites_mobile.pdf` | Full-page mobile screenshots of every successfully captured page |
| `output/ivobar95_narration.mp3`   | Professional British-English neural voice-over of all collected `<p>` text |

Screenshots (PNG) are kept in `screenshots/` for inspection.

## Configuration

Edit the constants at the top of `screenshot_and_narrate.py`:

| Constant | Default | Meaning |
|----------|---------|---------|
| `SEED_URL` | `https://ivobar95.netlify.app` | Starting page |
| `VIEWPORT` | `{720, 1640}` | Moto G9 Power resolution |
| `VOICE` | `en-GB-RyanNeural` | Edge TTS neural voice |
| `SKIP_NARRATION_SUBSTRINGS` | `("art", "infinityessentials", "source")` | Domains matching any of these are not narrated |
| `MAX_PAGES_PER_DOMAIN` | `3` | Safety limit |

## Notes

- Only hosts ending in `netlify.app` are followed (the site’s own ecosystem).
- A fresh browser context is created for every page to improve stability on image-heavy sites.
- The voice-over uses Microsoft Edge’s free neural TTS (`edge-tts`). No API key required.
- Long narration is **never truncated**: text is split into content-aware chunks, synthesised, then seamlessly merged with ffmpeg into one MP3.

## Optional: auto-push to GitHub (shareable links)

```bash
export GITHUB_TOKEN=ghp_your_personal_access_token
export GITHUB_REPO=yourusername/ivobar95-archive   # create empty repo first
python screenshot_and_narrate.py
```

After a successful run the raw file links will be printed:
- `https://github.com/…/raw/main/output/ivobar95_sites_mobile.pdf`
- `https://github.com/…/raw/main/output/ivobar95_narration.mp3`

Create the token at https://github.com/settings/tokens (classic, `repo` scope).

## MEGA upload

The script automatically logs into MEGA and uploads both the PDF and the MP3 after generation. Credentials are currently hardcoded in the script (change them there if needed).

## Running on GitHub (Actions)

1. Create a new repository and push this project.
2. Add a workflow file `.github/workflows/run.yml`:

```yaml
name: Capture & Narrate
on: [workflow_dispatch]   # run manually from the Actions tab
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: |
          sudo apt-get update && sudo apt-get install -y ffmpeg
          pip install -r requirements.txt
          playwright install --with-deps chromium
          python screenshot_and_narrate.py
      - uses: actions/upload-artifact@v4
        with:
          name: outputs
          path: output/
```

3. Go to the **Actions** tab → select the workflow → **Run workflow**.
4. When finished, download the artifact (PDF + MP3) or check the MEGA account for the uploaded files.

Optional: set repository secrets `GITHUB_TOKEN` is already provided by Actions; for the optional git-push feature you can still set `GITHUB_REPO`.

## License

MIT – feel free to adapt for your own archival / accessibility needs.
