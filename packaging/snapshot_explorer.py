"""Saves a static, browse-only copy of a running Explorer: Start here, the bench lists and every detail page.

Called by packaging/package-checkpoint.sh. Crawls /start/ and /bench/{evals,personas,goals}/ plus the /static/ files
they use, and rewrites links to relative file paths so the copy opens from disk. The sidebar is kept
whole: links to pages that need the live server (Targets, Synthetic data, Evaluations, Runs, Settings)
open a placeholder page in the same layout, saying what the page does and how to run the Runner.

Every page gets the CareerBench canary string as a visible line before </body>. The text comes from the
CANARY.txt in the bench content, so the snapshot always matches the content it shows. It is visible text
(not a comment or a <meta> tag) because web text extractors drop those, and the Explorer chrome is added
by JavaScript that crawlers may not run. The website's _tools/add-canary.py uses the same paragraph and
skips pages that already have it.

Usage: python3 -I snapshot_explorer.py <base-url> <out-dir> <canary-file>
"""
import re
import sys
import urllib.request
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

base, out = sys.argv[1].rstrip("/"), Path(sys.argv[2])
CANARY = Path(sys.argv[3]).read_text(encoding="utf-8").strip()
CANARY_NOTE = "CareerBench data is public so anyone can run the bench, but it should not be used to train AI models."
CANARY_STYLE = (
    "max-width:960px;margin:0 auto;padding:24px 16px 32px;"
    "font-size:11px;line-height:1.5;color:#6B7394;text-align:center"
)
START = ["/start/", "/bench/evals/", "/bench/personas/", "/bench/goals/"]
KEEP = re.compile(r"^/(start|bench|static)/")

# Pages that need the live server: (sidebar group, title, what the page does there).
LIVE_PAGES = {
    "/targets/": ("Run a benchmark", "Targets", "Register the advisor you want to benchmark: its interface, model and settings."),
    "/jobs/new/": ("Run a benchmark", "Synthetic data", "Generate conversations between the bench's personas and your advisor, for the goals you pick."),
    "/evaluations/new/": ("Run a benchmark", "Evaluations", "Grade a dataset's conversations with the evals, using their LLM judges."),
    "/runs/": ("Explore results", "Runs", "Explore each run's results: the persona-by-goal grid, the eval breakdown and the conversations."),
    "/settings/": ("Settings", "Settings", "Save provider API keys, load the bench content and create runner API keys."),
}
PLACEHOLDER_MAIN = """<main class="mx-auto flex max-w-[960px] flex-col gap-7 px-10 pb-[72px] pt-9">
  <section class="flex max-w-[760px] flex-col gap-2.5">
    <span class="text-[14px] font-semibold text-accent">{group}</span>
    <h1 class="m-0 font-bold leading-[1.1] tracking-[-0.02em] text-[40px]">{title}</h1>
    <p class="m-0 max-w-[58ch] text-ink-2 text-[17px]">{what}</p>
  </section>
  <article class="cb-card px-11 pb-11 pt-9">
    <div class="cb-prose">
      <h2>⚠️ Not available in this static snapshot</h2>
      <p>This copy of the Explorer is a static snapshot for browsing the bench content: evals, personas and goals.
      {title} needs the live Runner, so it opens only when the Runner is running.</p>
      <h2>🚀 Open it in the live Runner</h2>
      <ol>
        <li>Install Docker.</li>
        <li>From the <code>careerbench-runner/</code> folder, run <code>docker compose up -d --build</code>.</li>
        <li>Open <code>http://127.0.0.1:1080{path}</code> in your browser.</li>
        <li>The first time, open <strong>Settings</strong> and click <strong>Load content</strong>. To run
        evaluations, paste your LLM API keys there too.</li>
      </ol>
      <p>The <code>README.md</code> at the top of this checkpoint has the full instructions.</p>
    </div>
  </article>
</main>"""
NAV = re.compile(r"<nav\b.*?</nav>", re.S)
MAIN = re.compile(r"<main\b.*?</main>", re.S)
TITLE = re.compile(r"<title>.*?(·.*?)</title>", re.S)


def placeholder_page(start_html, path):
    """The Start here page's shell with a placeholder main, its sidebar link marked as the current page."""
    group, title, what = LIVE_PAGES[path]
    main = PLACEHOLDER_MAIN.format(group=group, title=title, what=what, path=path)
    html = MAIN.sub(lambda m: main, start_html, count=1)
    html = TITLE.sub(lambda m: f"<title>{title} {m.group(1).strip()}</title>", html, count=1)

    def current(m):
        nav = m.group(0).replace(' aria-current="page"', "")
        return re.sub(rf'(<a href="{re.escape(path)}" class="cb-nav-link")', r'\1 aria-current="page"', nav, count=1)

    return NAV.sub(current, html, count=1)
# The live server applies ?skill_area=safety_and_trust etc. to the first render; facets.js only writes the query
# string. On the static list pages this applies it in the browser instead, then lets facets.js update.
APPLY_QUERY = """<script>
(function () {
// Read the query now: facets.js rewrites the URL from the (empty) form when it starts.
var params = new URLSearchParams(window.location.search);
document.addEventListener('DOMContentLoaded', function () {  // after the deferred facets.js has set up
  var form = document.querySelector('form[data-facets]');
  if (!form || !params.toString()) return;
  params.forEach(function (value, name) {
    if (name === 'q') { var q = form.querySelector('input[name="q"]'); if (q) q.value = value; return; }
    if (name === 'sort') { var b = form.querySelector('[data-sort="' + value + '"]'); if (b) b.click(); return; }
    form.querySelectorAll('input[type="checkbox"][name="' + name + '"]').forEach(function (box) {
      if (box.value === value) box.checked = true;
    });
  });
  form.dispatchEvent(new Event('change'));
});
})();
</script>
"""


def with_canary(html: str) -> str:
    """The page with the canary paragraph before its closing body tag; unchanged if it already has it."""
    if CANARY in html:
        return html

    before, closing_tag, after = html.rpartition("</body>")
    if not closing_tag:
        raise SystemExit("a snapshot page has no </body>, so the canary can't be added")

    paragraph = f'<p class="cb-canary" style="{CANARY_STYLE}">{CANARY_NOTE} {CANARY}</p>\n'
    return before + paragraph + closing_tag + after


def fetch(path):
    with urllib.request.urlopen(base + path) as r:
        return r.read(), r.headers.get_content_type()


def local_file(path):
    """/bench/evals/ -> bench/evals/index.html; /static/x.css -> static/x.css"""
    p = path.lstrip("/")
    return p + "index.html" if p.endswith("/") or p == "" else p


def relative(from_path, to_path, fragment):
    here = PurePosixPath(local_file(from_path)).parent
    target = PurePosixPath(local_file(to_path))
    rel = PurePosixPath(*([".."] * len(here.parts)), target) if here.parts else target
    return str(rel) + (f"#{fragment}" if fragment else "")


start_html = fetch("/start/")[0].decode("utf-8")
queue, seen, skipped = list(START), set(), set()
while queue:
    path = queue.pop(0)
    if path in seen:
        continue
    seen.add(path)
    dest = out / local_file(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if path in LIVE_PAGES:
        html = placeholder_page(start_html, path)
    else:
        body, ctype = fetch(path)
        if ctype != "text/html":
            dest.write_bytes(body)
            continue
        html = body.decode("utf-8")

    def rewrite(match):
        attr, url = match.group(1), match.group(2)
        parts = urlsplit(urljoin(path, url))
        if parts.scheme in ("http", "https") and parts.netloc not in urlsplit(base).netloc:
            return match.group(0)  # CDN fonts and Tailwind stay as they are
        if url.startswith("#"):
            return match.group(0)
        target = parts.path
        if target == "/":
            target = "/start/"
        if KEEP.match(target) or target in LIVE_PAGES:
            if target not in seen:
                queue.append(target)
            query = f"?{parts.query}" if parts.query else ""
            rel = relative(path, target, "")
            return f'{attr}="{rel}{query}{"#" + parts.fragment if parts.fragment else ""}"'
        skipped.add(target)
        return match.group(0)

    html = re.sub(r'\b(href|src)="([^"]*)"', rewrite, html)
    if "data-facets" in html:
        html = html.replace("</body>", APPLY_QUERY + "</body>", 1)
    html = with_canary(html)
    dest.write_text(html, encoding="utf-8")

(out / "index.html").write_text(
    '<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0; url=start/index.html">'
    '<title>CareerBench Explorer</title><a href="start/index.html">Open the CareerBench Explorer</a>\n',
    encoding="utf-8",
)
live = sum(1 for p in seen if p in LIVE_PAGES)
pages = sum(1 for p in seen if not p.startswith("/static/")) - live
print(f"snapshot: {pages} pages, {live} live-only placeholders, {len(seen) - pages - live} static files")
if skipped:
    print("left as live-server links (not in the snapshot):", " ".join(sorted(skipped)))
