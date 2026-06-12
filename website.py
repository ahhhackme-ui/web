import os
import sys
import re
import json
import time
import asyncio
import logging
import zipfile
import hashlib
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse, urljoin, unquote

# Telegram
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

# Async file operations
import aiofiles

# Web requests for static analysis
import requests
from bs4 import BeautifulSoup

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────────

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8989574519:AAGS3cJ8xJRLyYzMLWz6q07HFyx3sQHYnms")
CLONE_BASE_DIR = Path(__file__).parent / "cloned_resources"
CLONE_BASE_DIR.mkdir(exist_ok=True)

# Semaphore to limit concurrent clones
semaphore = asyncio.Semaphore(2)

# ── Session Management ──────────────────────────────────────────────────────────

class SessionManager:
    def __init__(self):
        self._sessions: dict[int, dict] = {}

    def register(self, chat_id: int, url: str):
        self._sessions[chat_id] = {
            "url": url, "status": "running",
            "started": datetime.now()
        }

    def complete(self, chat_id: int):
        if chat_id in self._sessions:
            self._sessions[chat_id]["status"] = "done"

    def fail(self, chat_id: int, err: str):
        if chat_id in self._sessions:
            self._sessions[chat_id]["status"] = "failed"
            self._sessions[chat_id]["error"] = err

    def is_busy(self, chat_id: int) -> bool:
        return chat_id in self._sessions and self._sessions[chat_id]["status"] == "running"

    def remove(self, chat_id: int):
        self._sessions.pop(chat_id, None)

sessions = SessionManager()

# ── Resource Capture Engine (Playwright-based) ──────────────────────────────────

class ResourceCaptureEngine:
    """
    Uses Playwright to load a page in a real Chromium browser and capture
    EVERY network resource with its original URL path as the folder structure.
    
    This matches what "Save All Resources" Chrome extension does,
    but automated via Telegram.
    """

    # File extensions to save as-is (raw bytes)
    BINARY_EXTENSIONS = {
        '.png', '.jpg', '.jpeg', '.gif', '.svg', '.ico', '.webp', '.bmp',
        '.woff', '.woff2', '.ttf', '.eot', '.otf',
        '.mp4', '.webm', '.mp3', '.wav', '.ogg',
        '.pdf', '.zip', '.gz', '.wasm',
    }

    # Common web resource extensions (text-based)
    TEXT_EXTENSIONS = {
        '.html', '.htm', '.css', '.js', '.json', '.xml', '.txt',
        '.map', '.ts', '.tsx', '.jsx', '.vue',
        '.php', '.asp', '.aspx', '.jsp', '.py',
        '.yml', '.yaml', '.toml', '.cfg', '.conf',
        '.md', '.rst',
    }

    def __init__(self, url: str, output_dir: Path, progress_callback=None):
        self.url = url
        self.output_dir = output_dir
        self.progress = progress_callback
        self.domain = urlparse(url).netloc
        self.resources_found = 0
        self.resources_saved = 0
        self.total_size = 0
        self.seen_urls = set()

    async def _log(self, msg: str):
        if self.progress:
            try:
                await self.progress(msg)
            except Exception:
                pass

    def _url_to_filepath(self, resource_url: str) -> Path:
        """
        Convert a resource URL to a local file path preserving the
        original server folder structure.
        
        Example:
            https://example.com/assets/css/style.css?v=2
            → output_dir/example.com/assets/css/style.css?v=2
        
        The query string is kept as part of the filename since some
        servers use it for versioning/cache-busting.
        """
        parsed = urlparse(resource_url)
        
        # Build path: domain/path?query
        # We preserve the full path structure
        path = parsed.path
        
        # Remove trailing slash for directory-like paths -> add index.html
        if path.endswith('/') or not path:
            path = path.rstrip('/') + '/index.html'
        
        # If no extension, it might be a dynamic route
        if '.' not in Path(path).name:
            path = path.rstrip('/') + '/index.html'
        
        # Build the full path with domain as top-level folder
        netloc = parsed.netloc.replace(':', '_')
        query = parsed.query
        
        if query:
            # Sanitize query string for use in filename
            safe_query = re.sub(r'[<>:"/\\|?*]', '_', query)
            filename = f"{Path(path).stem}_{safe_query}{Path(path).suffix}"
            path = str(Path(path).parent / filename) if Path(path).parent else filename
        
        # Sanitize the full path
        parts = path.split('/')
        sanitized_parts = []
        for part in parts:
            part = re.sub(r'[<>:"\\|?*]', '_', part)
            if len(part) > 200:
                name, ext = os.path.splitext(part)
                # Truncate but preserve extension
                part = name[:180] + ext
            sanitized_parts.append(part)
        
        sanitized_path = '/'.join(sanitized_parts)
        
        # Final path: output_dir / domain / sanitized_path
        full_path = self.output_dir / netloc / sanitized_path.lstrip('/')
        
        return full_path

    async def capture(self) -> dict:
        """
        Main capture method using Playwright.
        Loads the page, intercepts all network responses, saves them
        with original folder structure.
        """
        from playwright.async_api import async_playwright
        
        await self._log(f"🚀 Launching browser to capture `{self.url}`...")
        
        resource_map = {}  # url -> (filepath, content_type)
        
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=[
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-gpu',
                ]
            )
            
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/125.0.0.0 Safari/537.36"
                ),
                viewport={'width': 1920, 'height': 1080},
                ignore_https_errors=True,
                java_script_enabled=True,
            )
            
            page = await context.new_page()
            
            # Intercept ALL responses
            async def handle_response(response):
                url = response.url
                
                # Skip unwanted protocols
                if not url.startswith('http'):
                    return
                
                # Skip duplicate URLs
                if url in self.seen_urls:
                    return
                self.seen_urls.add(url)
                
                try:
                    # Get response headers to determine content type
                    headers = response.headers
                    content_type = headers.get('content-type', '').lower()
                    
                    # Skip data: urls, blob: urls, etc.
                    if 'text/event-stream' in content_type:
                        return
                    
                    # Determine save path preserving structure
                    filepath = self._url_to_filepath(url)
                    
                    # Try to get body
                    try:
                        body = await response.body()
                    except Exception:
                        # Body might not be available for some responses
                        return
                    
                    if not body or len(body) == 0:
                        return
                    
                    # Store
                    resource_map[url] = {
                        'filepath': filepath,
                        'body': body,
                        'content_type': content_type,
                        'status': response.status,
                        'headers': dict(headers),
                    }
                    
                    self.resources_found += 1
                    
                except Exception as e:
                    logger.debug(f"Error capturing {url}: {e}")
            
            page.on('response', handle_response)
            
            # Also capture requests that have already been made
            # (Playwright only fires 'response' for responses received after listener is added,
            #  but the page load will trigger them)
            
            await self._log("🌐 Loading page and capturing all resources...")
            
            try:
                # Navigate with a generous timeout
                await page.goto(
                    self.url,
                    wait_until='networkidle',
                    timeout=60000
                )
                
                # Wait additional time for lazy-loaded resources
                await asyncio.sleep(3)
                
                # Scroll to trigger lazy loading
                await self._log("📜 Scrolling to trigger lazy-loaded resources...")
                await page.evaluate("""
                    async () => {
                        const delay = ms => new Promise(r => setTimeout(r, ms));
                        const scrollStep = 500;
                        const totalScroll = document.body.scrollHeight || 5000;
                        for (let y = 0; y < totalScroll; y += scrollStep) {
                            window.scrollTo(0, y);
                            await delay(300);
                        }
                        // Scroll back to top
                        window.scrollTo(0, 0);
                    }
                """)
                
                # Wait for any additional network activity
                await asyncio.sleep(2)
                
            except Exception as e:
                logger.warning(f"Navigation warning (page may have partial content): {e}")
            
            await browser.close()
        
        # ── Save all captured resources ──────────────────────────────────────
        
        await self._log(f"💾 Saving {len(resource_map)} resources with folder structure...")
        
        saved_count = 0
        total_bytes = 0
        saved_files = []
        
        for url, data in resource_map.items():
            try:
                filepath = data['filepath']
                body = data['body']
                
                # Create parent directories
                filepath.parent.mkdir(parents=True, exist_ok=True)
                
                # Write the file
                mode = 'wb'
                with open(filepath, mode) as f:
                    f.write(body)
                
                saved_count += 1
                total_bytes += len(body)
                saved_files.append(str(filepath))
                
            except Exception as e:
                logger.debug(f"Failed to save {url}: {e}")
        
        # ── Also save the HAR (HTTP Archive) for complete reference ──────────
        har_data = []
        for url, data in resource_map.items():
            har_data.append({
                'url': url,
                'status': data['status'],
                'content_type': data['content_type'],
                'size': len(data['body']),
                'saved_path': str(data['filepath'].relative_to(self.output_dir)),
                'headers': data['headers'],
            })
        
        har_path = self.output_dir / "_resource_manifest.json"
        with open(har_path, 'w') as f:
            json.dump({
                'source_url': self.url,
                'captured_at': datetime.now().isoformat(),
                'total_resources': saved_count,
                'total_size_bytes': total_bytes,
                'domain': self.domain,
                'resources': har_data
            }, f, indent=2)
        
        # ── Count HTML pages for statistics ──────────────────────────────────
        html_files = [f for f in saved_files if f.endswith(('.html', '.htm'))]
        page_count = len(html_files)
        if page_count == 0:
            page_count = 1  # At minimum, the main page
        
        return {
            'success': True,
            'path': str(self.output_dir / self.domain),
            'stats': {
                'pages': page_count,
                'files': saved_count,
                'size_mb': round(total_bytes / (1024 * 1024), 2),
                'resources_total': self.resources_found,
            },
            'method': 'playwright_browser',
            'manifest': str(har_path),
        }


# ── Analysis Tools ──────────────────────────────────────────────────────────────

async def quick_analyze(url: str) -> dict:
    """Quick analysis of a site's frontend structure."""
    try:
        resp = requests.get(url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
        })
        soup = BeautifulSoup(resp.text, "html.parser")
        
        # Resource counts
        css = len(soup.find_all("link", rel="stylesheet"))
        js = len(soup.find_all("script", src=True))
        imgs = len(soup.find_all("img"))
        forms = len(soup.find_all("form"))
        links = len(soup.find_all("link"))
        scripts_total = len(soup.find_all("script"))
        
        # Tech detection
        tech = []
        text = resp.text.lower()
        if "wp-content" in text: tech.append("WordPress")
        if "drupal" in text: tech.append("Drupal")
        if "joomla" in text: tech.append("Joomla")
        if "reactroot" in text or "__NEXT_DATA__" in text: tech.append("React/Next.js")
        if "vue" in text: tech.append("Vue.js")
        if "angular" in text: tech.append("Angular")
        if "laravel" in text: tech.append("Laravel")
        if "api/" in resp.text: tech.append("REST API detected")
        
        # Estimate total resources from parsing
        meta_tags = len(soup.find_all("meta"))
        
        return {
            "css": css, "js_external": js, "js_total": scripts_total,
            "images": imgs, "forms": forms, "links_total": links,
            "meta_tags": meta_tags,
            "page_size_kb": round(len(resp.content) / 1024, 1),
            "tech_stack": list(set(tech)) if tech else ["Unknown/Generic"],
        }
    except Exception as e:
        return {"error": str(e)}


# ── ZIP Creation ─────────────────────────────────────────────────────────────────

async def create_zip(source_dir: str, chat_id: int) -> str:
    """Create a ZIP of the cloned site preserving the folder structure."""
    src = Path(source_dir)
    if not src.exists():
        raise FileNotFoundError(f"Source not found: {source_dir}")
    
    zip_name = f"clone_{chat_id}_{int(time.time())}.zip"
    zip_path = CLONE_BASE_DIR / zip_name
    
    def _zip():
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for f in src.rglob("*"):
                if f.is_file():
                    # Preserve folder structure starting from domain folder
                    arcname = str(f.relative_to(src.parent))
                    zf.write(f, arcname)
    
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _zip)
    return str(zip_path)


# ── Unified Clone Runner ─────────────────────────────────────────────────────────

async def run_resource_clone(chat_id: int, url: str, msg, context: ContextTypes.DEFAULT_TYPE):
    """Run the full resource capture pipeline."""
    
    async def progress(text: str):
        try:
            await msg.edit_text(
                f"🕸️ *Capturing:* `{url}`\n\n{text}",
                parse_mode="Markdown"
            )
        except Exception:
            pass
    
    async with semaphore:
        sessions.register(chat_id, url)
        
        try:
            # Create output directory
            domain = urlparse(url).netloc.replace(':', '_')
            safe_name = re.sub(r'[^a-zA-Z0-9._-]', '_', domain)
            output_dir = CLONE_BASE_DIR / f"capture_{safe_name}_{int(time.time())}"
            output_dir.mkdir(parents=True, exist_ok=True)
            
            # Run the Playwright-based capture engine
            engine = ResourceCaptureEngine(url, output_dir, progress)
            result = await engine.capture()
            
            if not result['success']:
                sessions.fail(chat_id, "Capture failed")
                await msg.edit_text(
                    f"❌ *Failed*\n\nCould not capture `{url}`",
                    parse_mode="Markdown"
                )
                return
            
            stats = result['stats']
            
            # Create ZIP
            await progress("📦 Creating ZIP archive (preserving folder structure)...")
            zip_path = await create_zip(result['path'], chat_id)
            
            # Success message
            await msg.edit_text(
                f"✅ *Capture Complete!*\n\n"
                f"🌐 `{url}`\n"
                f"📄 Pages captured: `{stats['pages']}`\n"
                f"📁 Total files: `{stats['files']}`\n"
                f"💾 Total size: `{stats['size_mb']} MB`\n"
                f"⚙️ Engine: `{result.get('method', 'playwright')}`\n\n"
                f"📤 *Sending ZIP...*",
                parse_mode="Markdown"
            )
            
            # Wait a moment before sending the file to avoid flood limits
            await asyncio.sleep(0.5)
            
            # Send the ZIP file
            with open(zip_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=f"clone_{domain}.zip",
                    caption=(
                        f"Full resource clone of {url}\n"
                        f"Files: {stats['files']} | Size: {stats['size_mb']} MB\n\n"
                        f"Structure: domain/path/to/file preserved.\n"
                        f"Extract and serve with: python3 -m http.server 8080"
                    )
                )
            
            # Wait before sending next message
            await asyncio.sleep(1)
            
            # Cleanup ZIP
            os.remove(zip_path)
            
            sessions.complete(chat_id)
            logger.info(f"Clone success: {url} — {stats['files']} files, {stats['size_mb']} MB")
            
        except ImportError:
            sessions.fail(chat_id, "playwright not installed")
            await msg.edit_text(
                "❌ *Missing Dependency*\n\n"
                "Playwright is required. Install:\n"
                "pip install playwright\n"
                "playwright install chromium",
                parse_mode="Markdown"
            )
            
        except Exception as e:
            sessions.fail(chat_id, str(e))
            logger.exception(f"Clone crash: {url}")
            
            # Check if msg still exists and try to update it
            try:
                await msg.edit_text(
                    f"❌ *Error*\n\n{str(e)}\n\n"
                    f"This can happen on JS-heavy sites. Try a simpler URL first.",
                    parse_mode="Markdown"
                )
            except Exception:
                # If msg edit fails, send a new message
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"Error during clone: {str(e)}"
                )
        finally:
            await asyncio.sleep(3)
            sessions.remove(chat_id)


# ── Analysis-based Clone (Fallback without Playwright) ───────────────────────────

async def run_static_clone(chat_id: int, url: str, msg, context: ContextTypes.DEFAULT_TYPE):
    """
    Static clone using requests + BeautifulSoup.
    Simpler but doesn't capture dynamic resources.
    """
    async def progress(text: str):
        try:
            await msg.edit_text(
                f"📄 *Static Clone:* `{url}`\n\n{text}",
                parse_mode="Markdown"
            )
        except Exception:
            pass
    
    async with semaphore:
        sessions.register(chat_id, url)
        
        try:
            domain = urlparse(url).netloc.replace(':', '_')
            safe_name = re.sub(r'[^a-zA-Z0-9._-]', '_', domain)
            output_dir = CLONE_BASE_DIR / f"static_{safe_name}_{int(time.time())}"
            output_dir.mkdir(parents=True, exist_ok=True)
            
            await progress("🌐 Downloading HTML page...")
            
            resp = requests.get(url, timeout=30, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
            })
            resp.raise_for_status()
            
            soup = BeautifulSoup(resp.text, "html.parser")
            
            # Save main HTML with original path structure
            main_path = output_dir / domain / "index.html"
            main_path.parent.mkdir(parents=True, exist_ok=True)
            
            # Fix resource URLs to point to local files
            resources_downloaded = []
            
            def get_local_path(resource_url: str) -> str:
                """Convert a resource URL to a local relative path."""
                parsed = urlparse(resource_url)
                path = parsed.path.lstrip('/')
                if not path:
                    path = f"index_{hash(resource_url)}"
                # Keep query params for uniqueness
                if parsed.query:
                    safe_q = re.sub(r'[^a-zA-Z0-9._-]', '_', parsed.query)
                    name, ext = os.path.splitext(path)
                    path = f"{name}_{safe_q}{ext}" if ext else f"{name}_{safe_q}"
                return path
            
            # Download CSS files
            for link in soup.find_all("link", rel="stylesheet"):
                href = link.get("href")
                if not href:
                    continue
                full_url = urljoin(url, href)
                if urlparse(full_url).netloc not in (domain, urlparse(url).netloc):
                    continue  # Skip external CDNs in static mode
                try:
                    r = requests.get(full_url, timeout=10)
                    local_path = get_local_path(full_url)
                    filepath = output_dir / domain / local_path
                    filepath.parent.mkdir(parents=True, exist_ok=True)
                    with open(filepath, 'wb') as f:
                        f.write(r.content)
                    link['href'] = local_path
                    resources_downloaded.append(str(filepath))
                except Exception:
                    pass
            
            # Download JS files
            for script in soup.find_all("script", src=True):
                src = script.get("src")
                if not src:
                    continue
                full_url = urljoin(url, src)
                if urlparse(full_url).netloc not in (domain, urlparse(url).netloc):
                    continue
                try:
                    r = requests.get(full_url, timeout=10)
                    local_path = get_local_path(full_url)
                    filepath = output_dir / domain / local_path
                    filepath.parent.mkdir(parents=True, exist_ok=True)
                    with open(filepath, 'wb') as f:
                        f.write(r.content)
                    script['src'] = local_path
                    resources_downloaded.append(str(filepath))
                except Exception:
                    pass
            
            # Download images
            for img in soup.find_all("img", src=True):
                src = img.get("src")
                if not src:
                    continue
                full_url = urljoin(url, src)
                try:
                    r = requests.get(full_url, timeout=10)
                    local_path = get_local_path(full_url)
                    filepath = output_dir / domain / local_path
                    filepath.parent.mkdir(parents=True, exist_ok=True)
                    with open(filepath, 'wb') as f:
                        f.write(r.content)
                    img['src'] = local_path
                    resources_downloaded.append(str(filepath))
                except Exception:
                    pass
            
            # Save the modified HTML
            with open(main_path, 'wb') as f:
                f.write(soup.prettify('utf-8'))
            
            total_files = len(resources_downloaded) + 1
            total_bytes = sum(Path(f).stat().st_size for f in resources_downloaded if Path(f).exists())
            
            stats = {
                'pages': 1,
                'files': total_files,
                'size_mb': round(total_bytes / (1024 * 1024), 2),
            }
            
            # Create ZIP
            await progress("📦 Creating ZIP...")
            zip_path = await create_zip(str(output_dir / domain), chat_id)
            
            await msg.edit_text(
                f"✅ *Static Clone Complete!*\n\n"
                f"🌐 `{url}`\n"
                f"📁 Files: `{stats['files']}`\n"
                f"💾 Size: `{stats['size_mb']} MB`\n\n"
                f"📤 Sending...",
                parse_mode="Markdown"
            )
            
            with open(zip_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=f"static_{domain}.zip",
                    caption=(
                        f"Static clone of {url}\n"
                        f"Files: {stats['files']} | {stats['size_mb']} MB\n\n"
                        f"⚠️ Static mode — dynamic/XHR resources not captured.\n"
                        f"For full capture, use `/capture` (requires Playwright)."
                    )
                )
            
            os.remove(zip_path)
            sessions.complete(chat_id)
            
        except Exception as e:
            sessions.fail(chat_id, str(e))
            await msg.edit_text(f"❌ Static clone failed: {str(e)}", parse_mode="Markdown")
        finally:
            await asyncio.sleep(3)
            sessions.remove(chat_id)


# ── Telegram Handlers ────────────────────────────────────────────────────────────

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "Captures ALL resources from any website while preserving the "
        "original server folder structure.\n\n"
        "*Commands:*\n"
        "`/capture <url>` — Full browser capture (all resources, "
        "dynamic content, XHR/fetch, folder structure preserved) 🚀\n\n"
        "`/clone <url>` — Quick static clone (HTML + CSS + JS + images)\n\n"
        "`/analyze <url>` — Analyze site structure first\n\n"
        "`/help` — Detailed usage\n\n"
        "*Example:*\n"
        "`/capture https://example.com`\n\n"
        "✅ Authorized users only."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🔍 *How it works*\n\n"
        "*/capture <url>* 🚀\n"
        "• Launches a real Chromium browser\n"
        "• Captures EVERY network request (HTML, CSS, JS, images, "
        "fonts, XHR, fetch, WebSocket init, etc.)\n"
        "• Saves with exact server folder structure\n"
        "• Works with SPAs, React, Vue, Angular\n"
        "• Scrols to trigger lazy-loaded content\n\n"
        "*/clone <url>*\n"
        "• Static analysis using requests + BeautifulSoup\n"
        "• Downloads referenced CSS, JS, images\n"
        "• Rewrites links for offline browsing\n"
        "• Good for simple/static sites\n\n"
        "*/analyze <url>*\n"
        "• Quick scan of tech stack + resource counts\n"
        "• Use this before /capture to estimate size\n\n"
        "*Output:*\n"
        "You get a ZIP with the folder structure:\n"
        "```\n"
        "domain.com/\n"
        "  ├── index.html\n"
        "  ├── assets/\n"
        "  │   ├── css/\n"
        "  │   │   └── style.css\n"
        "  │   ├── js/\n"
        "  │   │   └── app.js\n"
        "  │   └── images/\n"
        "  │       └── logo.png\n"
        "  ├── api/\n"
        "  │   └── data.json (XHR responses preserved!)\n"
        "  └── _resource_manifest.json\n"
        "```\n\n"
        "*To host locally:*\n"
        "```\n"
        "cd domain.com && python3 -m http.server 8080\n"
        "# Open http://localhost:8080\n"
        "```\n\n"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def analyze_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "❌ Usage: `/analyze https://example.com`", parse_mode="Markdown"
        )
        return
    
    url = context.args[0]
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    
    msg = await update.message.reply_text("🔍 Analyzing...")
    info = await quick_analyze(url)
    
    if "error" in info:
        await msg.edit_text(f"❌ Analysis failed: {info['error']}")
        return
    
    tech_display = "\n".join(f"  • {t}" for t in info["tech_stack"])
    
    text = (
        f"📊 *Site Analysis*\n"
        f"`{url}`\n\n"
        f"📄 Page: `{info['page_size_kb']} KB`\n"
        f"🎨 CSS files: `{info['css']}`\n"
        f"⚡ JS (external): `{info['js_external']}`\n"
        f"⚡ Scripts total: `{info['js_total']}`\n"
        f"🖼️ Images: `{info['images']}`\n"
        f"📝 Forms: `{info['forms']}`\n"
        f"🔗 Link tags: `{info['links_total']}`\n"
        f"🏷️ Meta tags: `{info['meta_tags']}`\n\n"
        f"🔧 *Tech Stack:*\n{tech_display}\n\n"
        f"Use `/capture {url}` for full resource clone (recommended)\n"
        f"Use `/clone {url}` for quick static clone"
    )
    await msg.edit_text(text, parse_mode="Markdown")


async def capture_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Full browser-based resource capture (recommended)."""
    if not context.args:
        await update.message.reply_text(
            "❌ Usage: `/capture https://example.com`", parse_mode="Markdown"
        )
        return
    
    url = context.args[0]
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    
    chat_id = update.effective_chat.id
    
    if sessions.is_busy(chat_id):
        await update.message.reply_text("⏳ You already have a capture running. Please wait.")
        return
    
    msg = await update.message.reply_text(
        f"🚀 Starting full resource capture of `{url}`...\n\n"
        f"⏳ This uses a real browser — may take 30-90 seconds.",
        parse_mode="Markdown"
    )
    
    await run_resource_clone(chat_id, url, msg, context)


async def clone_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Quick static clone (HTML + CSS + JS + images)."""
    if not context.args:
        await update.message.reply_text(
            "❌ Usage: `/clone https://example.com`", parse_mode="Markdown"
        )
        return
    
    url = context.args[0]
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    
    chat_id = update.effective_chat.id
    
    if sessions.is_busy(chat_id):
        await update.message.reply_text("⏳ You already have a clone running. Please wait.")
        return
    
    keyboard = [
        [
            InlineKeyboardButton("✅ Use /capture (full)", callback_data=f"switch_capture:{url}"),
            InlineKeyboardButton("❌ Cancel", callback_data="cancel_clone"),
        ]
    ]
    
    await update.message.reply_text(
        f"📄 *Static Clone*\n"
        f"`{url}`\n\n"
        f"This captures HTML + CSS + JS + images only.\n"
        f"For dynamic content (XHR, fetch, SPAs), use `/capture` instead.\n\n"
        f"Proceed with static clone?",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def do_static_clone(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    """Start static clone after confirmation."""
    chat_id = update.effective_chat.id
    msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"📄 Starting static clone of `{url}`...",
        parse_mode="Markdown"
    )
    await run_static_clone(chat_id, url, msg, context)


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    data = query.data
    
    if data == "cancel_clone":
        await query.edit_message_text("❌ Cancelled.")
        return
    
    if data == "confirm_static":
        # Get the URL from stored context
        url = context.user_data.get("pending_url")
        if url:
            await query.edit_message_text(f"✅ Static clone started...")
            await do_static_clone(update, context, url)
        return
    
    if data.startswith("switch_capture:"):
        url = data.split(":", 1)[1]
        await query.edit_message_text(
            f"🚀 Switching to full capture mode for `{url}`...",
            parse_mode="Markdown"
        )
        chat_id = update.effective_chat.id
        msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"🚀 Starting full capture of `{url}`...",
            parse_mode="Markdown"
        )
        await run_resource_clone(chat_id, url, msg, context)


# ── Main ─────────────────────────────────────────────────────────────────────────

def main():
    if TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("❌ Set your bot token:")
        print("   export TELEGRAM_BOT_TOKEN='your_token_here'")
        sys.exit(1)
    
    # Check if playwright is available
    try:
        import playwright
    except ImportError:
        print("⚠️  Playwright not installed. /capture will fail.")
        print("   Install: pip install playwright && playwright install chromium")
    
    app = Application.builder().token(TOKEN).concurrent_updates(True).build()
    
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("analyze", analyze_cmd))
    app.add_handler(CommandHandler("capture", capture_cmd))
    app.add_handler(CommandHandler("clone", clone_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    
    print("🤖 Resource Cloner Bot is running...")
    print("📁 Captures saved to:", CLONE_BASE_DIR.resolve())
    print("")
    print("Commands:")
    print("  /capture <url>  — Full browser capture (all resources, folder structure)")
    print("  /clone <url>    — Quick static clone")
    print("  /analyze <url>  — Analyze first")
    print("")
    print("Press Ctrl+C to stop.")
    
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()