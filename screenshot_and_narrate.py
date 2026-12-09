#!/usr/bin/env python3
"""
ivobar95 Mobile Screencapture + Narration
=========================================

Exhaustively visits https://ivobar95.netlify.app and linked Netlify domains
found in hrefs. Takes full-page screenshots at Moto G9 Power resolution
(720×1640) with a headless Chromium browser after assets have fully loaded,
converts them to PDF (one page per captured page), and produces a single
professional AI voice-over MP3 of all visible text inside <p> elements
(excluding image captions / figcaptions).

Narration is skipped for any domain whose host contains:
  - "art"
  - "infinityessentials"
  - "source"

Outputs:
  - output/ivobar95_sites_mobile.pdf
  - output/ivobar95_narration.mp3   (content-aware chunks → seamless merge, never truncated)

Optional env vars for auto-publish:
  GITHUB_TOKEN + GITHUB_REPO  → push PDF & MP3 and print shareable raw links

Requirements:
  pip install -r requirements.txt
  playwright install chromium
  ffmpeg (system package, for MP3 merge)
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlparse

import edge_tts
import img2pdf
from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from pypdf import PdfWriter

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SEED_URL = "https://ivobar95.netlify.app"

# Moto G9 Power display
VIEWPORT = {"width": 720, "height": 1640}
DEVICE_SCALE_FACTOR = 1.5
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 11; moto g power (2021)) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Mobile Safari/537.36"
)

# Only follow netlify.app hosts (the ecosystem of the seed site)
ALLOWED_HOST_SUFFIX = "netlify.app"

# Domains matching any of these substrings (case-insensitive) get NO narration
SKIP_NARRATION_SUBSTRINGS = ("art", "infinityessentials", "source")

MAX_PAGES_PER_DOMAIN = 3
LOAD_TIMEOUT_MS = 45_000
EXTRA_WAIT_MS = 2_500

# Professional British English neural voice (matches site lang="en-GB")
VOICE = "en-GB-RyanNeural"
VOICE_RATE = "+0%"          # natural speed
VOICE_VOLUME = "+0%"

# Paths (relative to this script)
SCRIPT_DIR = Path(__file__).resolve().parent
SCREENSHOTS_DIR = SCRIPT_DIR / "screenshots"
OUTPUT_DIR = SCRIPT_DIR / "output"
FINAL_PDF = OUTPUT_DIR / "ivobar95_sites_mobile.pdf"
FINAL_MP3 = OUTPUT_DIR / "ivobar95_narration.mp3"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = "https"
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def is_page_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    skip_ext = (
        ".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
        ".ico", ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".webm",
        ".pdf", ".xml", ".json", ".txt", ".map"
    )
    if any(path.endswith(ext) for ext in skip_ext):
        return False
    if "/wp-content/" in path or path.startswith("/css/"):
        return False
    return True


def should_skip_narration(host: str) -> bool:
    host_l = host.lower()
    return any(s in host_l for s in SKIP_NARRATION_SUBSTRINGS)


def clean_paragraph_text(text: str) -> str:
    """Collapse whitespace and drop empty / purely decorative strings."""
    text = re.sub(r"\s+", " ", text).strip()
    # Drop strings that are only punctuation / symbols / whitespace
    if not re.search(r"[A-Za-z0-9]", text):
        return ""
    return text


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------

async def wait_for_assets(page: Page) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=LOAD_TIMEOUT_MS)
    except Exception:
        pass
    await page.wait_for_timeout(EXTRA_WAIT_MS)
    # Promote lazy images
    await page.evaluate("""
        () => {
            document.querySelectorAll('img[loading="lazy"]').forEach(img => {
                img.loading = 'eager';
                if (img.dataset && img.dataset.src) img.src = img.dataset.src;
            });
        }
    """)
    await page.wait_for_timeout(1_200)


async def extract_links(page: Page, base_url: str) -> list[tuple[str, str]]:
    raw = await page.evaluate("""
        () => {
            const results = [];
            for (const a of document.querySelectorAll('a[href]')) {
                const href = a.getAttribute('href');
                if (!href || href.startsWith('#') || href.startsWith('mailto:') ||
                    href.startsWith('javascript:')) continue;
                let text = (a.textContent || '').replace(/\\s+/g, ' ').trim();
                if (!text) {
                    const img = a.querySelector('img');
                    if (img) text = (img.alt || img.title || '[image link]').trim();
                }
                results.push({href, text: text || ''});
            }
            return results;
        }
    """)
    out = []
    for item in raw:
        abs_url = urljoin(base_url, item["href"])
        if abs_url.startswith("http"):
            out.append((abs_url, item["text"]))
    return out


async def extract_visible_p_text(page: Page) -> list[str]:
    """Return ordered list of visible text content from <p> elements only.
    Explicitly excludes figcaptions and any text that lives only inside
    <figure> captions.
    """
    texts = await page.evaluate("""
        () => {
            const results = [];
            // Only direct paragraph elements that are not inside a figcaption
            const paragraphs = document.querySelectorAll('p');
            for (const p of paragraphs) {
                // Skip if this <p> is (or is inside) a figcaption
                if (p.closest('figcaption')) continue;
                // Skip hidden elements
                const style = window.getComputedStyle(p);
                if (style.display === 'none' || style.visibility === 'hidden' ||
                    style.opacity === '0') continue;
                const text = (p.innerText || p.textContent || '').trim();
                if (text) results.push(text);
            }
            return results;
        }
    """)
    cleaned = []
    for t in texts:
        c = clean_paragraph_text(t)
        if c:
            cleaned.append(c)
    return cleaned


# ---------------------------------------------------------------------------
# Core crawl + screenshot + text collection
# ---------------------------------------------------------------------------

async def crawl() -> tuple[dict[str, list[tuple[str, Path]]], dict[str, list[str]]]:
    """
    Returns:
      domain_pages: host -> [(url, png_path), ...]
      domain_texts: host -> [paragraph1, paragraph2, ...]  (only for non-skipped hosts)
    """
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    visited: set[str] = set()
    domain_pages: dict[str, list[tuple[str, Path]]] = defaultdict(list)
    domain_texts: dict[str, list[str]] = defaultdict(list)
    queue: list[str] = [SEED_URL]

    async with async_playwright() as p:
        browser: Browser = await p.chromium.launch(
            headless=True,
            args=["--disable-dev-shm-usage", "--no-sandbox", "--disable-gpu"],
        )

        while queue:
            url = queue.pop(0)
            norm = normalize_url(url)
            if norm in visited or not is_page_url(norm):
                continue

            parsed = urlparse(norm)
            host = parsed.netloc
            if not host.endswith(ALLOWED_HOST_SUFFIX):
                continue
            if len(domain_pages[host]) >= MAX_PAGES_PER_DOMAIN:
                continue

            print(f"[*] {norm}")

            # Fresh context + page per visit for stability
            context: BrowserContext = await browser.new_context(
                viewport=VIEWPORT,
                device_scale_factor=DEVICE_SCALE_FACTOR,
                user_agent=USER_AGENT,
                is_mobile=True,
                has_touch=True,
                locale="en-GB",
            )
            page: Page = await context.new_page()

            try:
                resp = await page.goto(
                    norm, wait_until="domcontentloaded", timeout=LOAD_TIMEOUT_MS
                )
                if resp and resp.status >= 400:
                    print(f"    skip (HTTP {resp.status})")
                    await context.close()
                    continue

                await wait_for_assets(page)

                # Screenshot
                safe = re.sub(r"[^a-zA-Z0-9._-]", "_", f"{host}{parsed.path or '_root'}")
                png_path = SCREENSHOTS_DIR / f"{safe}.png"
                await page.screenshot(path=str(png_path), full_page=True, type="png")
                print(f"    screenshot → {png_path.name}")

                domain_pages[host].append((norm, png_path))
                visited.add(norm)

                # Text for narration (only if not excluded)
                if not should_skip_narration(host):
                    paras = await extract_visible_p_text(page)
                    if paras:
                        domain_texts[host].extend(paras)
                        print(f"    collected {len(paras)} <p> block(s) for narration")
                    else:
                        print("    no visible <p> text")
                else:
                    print("    narration skipped (domain exclusion rule)")

                # Discover further links
                for link_url, text in await extract_links(page, norm):
                    nlink = normalize_url(link_url)
                    if (
                        nlink not in visited
                        and nlink not in queue
                        and is_page_url(nlink)
                        and urlparse(nlink).netloc.endswith(ALLOWED_HOST_SUFFIX)
                    ):
                        queue.append(nlink)

            except Exception as exc:
                print(f"    error: {exc}")
            finally:
                await context.close()

        await browser.close()

    return domain_pages, domain_texts


# ---------------------------------------------------------------------------
# PDF + MP3 generation
# ---------------------------------------------------------------------------

def build_pdf(domain_pages: dict[str, list[tuple[str, Path]]]) -> Path:
    """Stitch all screenshots vertically into one continuous (single-page) PDF."""
    from PIL import Image

    png_paths: list[Path] = []
    for host in sorted(domain_pages.keys()):
        for _, png in domain_pages[host]:
            if png.exists():
                png_paths.append(png)

    if not png_paths:
        raise RuntimeError("No screenshots were captured")

    images = [Image.open(p).convert("RGB") for p in png_paths]
    width = max(im.width for im in images)
    total_height = sum(im.height for im in images)

    continuous = Image.new("RGB", (width, total_height), (255, 255, 255))
    y = 0
    for im in images:
        continuous.paste(im, (0, y))
        y += im.height

    # Save intermediate tall PNG then convert to single-page PDF
    tall_png = OUTPUT_DIR / "_continuous.png"
    continuous.save(tall_png, "PNG")
    with open(FINAL_PDF, "wb") as f:
        f.write(img2pdf.convert(str(tall_png)))
    tall_png.unlink(missing_ok=True)
    print(f"[✓] Continuous PDF written: {FINAL_PDF} ({len(png_paths)} screenshots stitched)")
    return FINAL_PDF


def _chunk_text(text: str, max_chars: int = 4500) -> list[str]:
    """Split text into content-aware chunks (prefer paragraph / sentence boundaries)."""
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining.strip())
            break
        # Prefer split on double newline (paragraph), then sentence, then space
        cut = remaining.rfind("\n\n", 0, max_chars)
        if cut < max_chars // 3:
            cut = remaining.rfind(". ", 0, max_chars)
            if cut < max_chars // 3:
                cut = remaining.rfind(" ", 0, max_chars)
                if cut < max_chars // 3:
                    cut = max_chars
            else:
                cut += 1  # keep the period
        chunk = remaining[:cut].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip()
    return chunks


async def build_mp3(domain_texts: dict[str, list[str]]) -> Path | None:
    """Concatenate all collected paragraphs, synthesise in content-aware chunks,
    then merge into one seamless MP3 (never truncates)."""
    parts: list[str] = []
    for host in sorted(domain_texts.keys()):
        paras = domain_texts[host]
        if not paras:
            continue
        parts.append(f"From {host}.")
        parts.extend(paras)

    full_script = "\n\n".join(parts).strip()
    if not full_script:
        print("[!] No text collected for narration – skipping MP3")
        return None

    chunks = _chunk_text(full_script, max_chars=4500)
    print(f"[*] Synthesising voice-over ({len(full_script)} chars → {len(chunks)} chunk(s)) with {VOICE} …")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        chunk_files: list[Path] = []
        for i, chunk in enumerate(chunks):
            out = tmp_path / f"chunk_{i:03d}.mp3"
            communicate = edge_tts.Communicate(
                chunk, VOICE, rate=VOICE_RATE, volume=VOICE_VOLUME
            )
            await communicate.save(str(out))
            chunk_files.append(out)
            print(f"    chunk {i+1}/{len(chunks)} done")

        # Merge with ffmpeg (stream copy, no re-encode)
        list_file = tmp_path / "list.txt"
        list_file.write_text(
            "\n".join(f"file '{f.resolve()}'" for f in chunk_files), encoding="utf-8"
        )
        cmd = [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(list_file), "-c", "copy", str(FINAL_MP3),
        ]
        subprocess.run(cmd, check=True, capture_output=True)
    print(f"[✓] MP3 written: {FINAL_MP3}")
    return FINAL_MP3


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main() -> None:
    print("=" * 60)
    print("ivobar95 Mobile Screencapture + Professional Narration")
    print(f"Seed          : {SEED_URL}")
    print(f"Viewport      : {VIEWPORT['width']}×{VIEWPORT['height']} (Moto G9 Power)")
    print(f"Voice         : {VOICE}")
    print(f"Skip narration: hosts containing {SKIP_NARRATION_SUBSTRINGS}")
    print("=" * 60)

    domain_pages, domain_texts = await crawl()

    if not domain_pages:
        print("No pages captured. Exiting.")
        sys.exit(1)

    print("\n--- Building PDF ---")
    build_pdf(domain_pages)

    print("\n--- Building MP3 ---")
    await build_mp3(domain_texts)

    # Summary
    print("\n=== Summary ===")
    total_pages = sum(len(v) for v in domain_pages.values())
    print(f"Domains captured : {len(domain_pages)}")
    print(f"Pages screenshotted: {total_pages}")
    for host in sorted(domain_pages):
        n = len(domain_pages[host])
        narr = "yes" if host in domain_texts and domain_texts[host] else "skipped/no text"
        print(f"  {host}: {n} page(s)  |  narration: {narr}")
    print(f"\nPDF → {FINAL_PDF}")
    if FINAL_MP3.exists():
        print(f"MP3 → {FINAL_MP3}")

    # Upload PDF + MP3 to MEGA
    _upload_to_mega()

    # Optional: push outputs to a GitHub repo (set GITHUB_TOKEN + GITHUB_REPO)
    _maybe_push_to_github()
    print("Done.")


def _upload_to_mega() -> None:
    """Upload the generated PDF and MP3 to the configured MEGA account."""
    print("\n--- Uploading to MEGA ---")
    try:
        from mega import Mega
        mega = Mega()
        m = mega.login("ivobaremail@proton.me", "Hondenkoekje88!")
        for path in (FINAL_PDF, FINAL_MP3):
            if path.exists():
                print(f"    uploading {path.name} …")
                link = m.upload(str(path))
                public = m.get_upload_link(link)
                print(f"    [✓] {path.name} → {public}")
            else:
                print(f"    skip (missing): {path.name}")
    except Exception as exc:
        print(f"[!] MEGA upload failed: {exc}")


def _maybe_push_to_github() -> None:
    """If GITHUB_TOKEN and GITHUB_REPO env vars are set, commit & push the
    output files so shareable links become available.
    Example:
      export GITHUB_TOKEN=ghp_xxxxxxxx
      export GITHUB_REPO=youruser/ivobar95-archive
    """
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPO")  # e.g. "username/repo-name"
    if not token or not repo:
        return

    print("\n--- Publishing to GitHub ---")
    try:
        # Ensure we are inside a git repo (init if needed)
        if not (SCRIPT_DIR / ".git").exists():
            subprocess.run(["git", "init"], cwd=SCRIPT_DIR, check=True, capture_output=True)
            subprocess.run(
                ["git", "remote", "add", "origin", f"https://x-access-token:{token}@github.com/{repo}.git"],
                cwd=SCRIPT_DIR, check=True, capture_output=True,
            )
        else:
            # Update remote URL with token
            subprocess.run(
                ["git", "remote", "set-url", "origin", f"https://x-access-token:{token}@github.com/{repo}.git"],
                cwd=SCRIPT_DIR, check=True, capture_output=True,
            )

        subprocess.run(["git", "add", "output/ivobar95_sites_mobile.pdf", "output/ivobar95_narration.mp3", "README.md"], cwd=SCRIPT_DIR, capture_output=True)
        subprocess.run(["git", "config", "user.email", "bot@local"], cwd=SCRIPT_DIR, capture_output=True)
        subprocess.run(["git", "config", "user.name", "ivobar95-bot"], cwd=SCRIPT_DIR, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Add latest PDF + narration MP3"], cwd=SCRIPT_DIR, capture_output=True)
        subprocess.run(["git", "branch", "-M", "main"], cwd=SCRIPT_DIR, capture_output=True)
        r = subprocess.run(["git", "push", "-u", "origin", "main"], cwd=SCRIPT_DIR, capture_output=True, text=True)
        if r.returncode == 0:
            print(f"[✓] Pushed to https://github.com/{repo}")
            print(f"    PDF : https://github.com/{repo}/raw/main/output/ivobar95_sites_mobile.pdf")
            print(f"    MP3 : https://github.com/{repo}/raw/main/output/ivobar95_narration.mp3")
        else:
            print(f"[!] git push failed:\n{r.stderr}")
    except Exception as exc:
        print(f"[!] GitHub publish error: {exc}")


if __name__ == "__main__":
    asyncio.run(main())
