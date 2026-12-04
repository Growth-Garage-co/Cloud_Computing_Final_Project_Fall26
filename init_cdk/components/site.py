"""The demo website the origin serves."""

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Cloud CDN Demo</title>
  <link rel="stylesheet" href="/assets/style.css">
</head>
<body>
  <main>
    <p class="eyebrow">Cloud Computing Final Project</p>
    <h1>Hello from the origin</h1>
    <p class="lede">This page lives on origin servers in N. Virginia. Edge servers around the
      world keep a copy, so visitors get it from somewhere close.</p>

    <p class="served-by"><!--served-by-->Served directly by the origin</p>

    <dl class="facts">
      <div><dt>Origin instance that produced this copy</dt><dd>__INSTANCE_ID__</dd></div>
      <div><dt>Origin availability zone</dt><dd>__AZ__</dd></div>
    </dl>

    <h2>Try it</h2>
    <ul class="links">
      <li><a href="/assets/sample-1mb.bin">1 MB test file</a> <span>cached for a day</span></li>
      <li><a href="/api/now">/api/now</a> <span>never cached, always from the origin</span></li>
    </ul>
  </main>
</body>
</html>
"""

STYLE_CSS = """:root { color-scheme: light dark; --accent: light-dark(#1d4ed8, #8ab4ff); }
* { box-sizing: border-box; }
body {
  margin: 0;
  font: 16px/1.55 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  background: Canvas;
  color: CanvasText;
}
main { max-width: 40rem; margin: 0 auto; padding: 3rem 1.25rem 4rem; }
.eyebrow { margin: 0; font-size: .8rem; letter-spacing: .08em; text-transform: uppercase; opacity: .65; }
h1 { margin: .25rem 0 .75rem; font-size: clamp(1.8rem, 6vw, 2.6rem); line-height: 1.15; }
h2 { margin-top: 2.5rem; font-size: 1.1rem; }
.lede { margin: 0 0 1.5rem; opacity: .8; }
.served-by {
  display: inline-block;
  margin: 0;
  padding: .45rem .8rem;
  border-radius: 999px;
  background: color-mix(in srgb, var(--accent) 14%, transparent);
  color: var(--accent);
  font-weight: 600;
  font-size: .95rem;
}
.facts { display: grid; gap: .75rem; margin: 2rem 0 0; }
.facts div { padding: .75rem 1rem; border: 1px solid color-mix(in srgb, CanvasText 15%, transparent); border-radius: .6rem; }
.facts dt { font-size: .8rem; opacity: .65; }
.facts dd { margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.links { padding: 0; list-style: none; }
.links li { padding: .6rem 0; border-bottom: 1px solid color-mix(in srgb, CanvasText 10%, transparent); }
.links span { display: block; font-size: .85rem; opacity: .6; }
a { color: var(--accent); }
"""
