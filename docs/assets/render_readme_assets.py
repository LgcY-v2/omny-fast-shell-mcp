"""Render dual-theme README hero and measured benchmark plates via headless Chromium Playwright.

Self-contained generator using locally bundled SIL OFL variable fonts in ./fonts.
Outputs (@2x retina PNG with transparent rounded outer corners):
  - hero-dark.png   / hero-light.png   (2560x840)
  - bench-dark.png  / bench-light.png  (2560x1184)

Enforces automated font-loaded, zero-overflow, and bounding-box containment gates before capture.
"""
from __future__ import annotations

import argparse
import base64
from pathlib import Path
from playwright.sync_api import sync_playwright

ASSETS_DIR = Path(__file__).resolve().parent
FONTS_DIR = ASSETS_DIR / "fonts"

BUNDLED_FONTS = {
    "Sora": FONTS_DIR / "sora-latin-wght.woff2",
    "Geist": FONTS_DIR / "geist-latin-wght.woff2",
    "Geist Mono": FONTS_DIR / "geist-mono-latin-wght.woff2",
}


def font_faces_css(names: list[str]) -> str:
    blocks: list[str] = []
    for name in names:
        p = BUNDLED_FONTS[name]
        if not p.is_file():
            raise FileNotFoundError(f"missing bundled font: {p}")
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        blocks.append(
            f"""@font-face {{
  font-family: '{name}';
  src: url('data:font/woff2;base64,{b64}') format('woff2');
  font-weight: 100 900;
  font-style: normal;
  font-display: block;
}}"""
        )
    return "\n".join(blocks)


# Visual World: "Chronograph Execution Bus"
# Machined carbon & drafting ivory + molten signal amber + crimson baseline wall + kernel teal
THEMES = {
    "dark": {
        "frame_bg": (
            "radial-gradient(660px 380px at 88% 8%, rgba(245, 158, 11, 0.13), transparent 68%),"
            "radial-gradient(480px 320px at 14% 96%, rgba(45, 212, 191, 0.08), transparent 66%),"
            "linear-gradient(180deg, #101216 0%, #0A0B0E 100%)"
        ),
        "border": "rgba(255, 255, 255, 0.11)",
        "rim": "linear-gradient(90deg, transparent 5%, rgba(245, 158, 11, 0.62) 34%, rgba(255, 255, 255, 0.22) 72%, transparent 95%)",
        "ruler": "rgba(255, 255, 255, 0.045)",
        "ink": "#F4F5F7",
        "ink_2": "#A1A7B3",
        "ink_3": "#6F7785",
        "amber": "#F59E0B",
        "amber_hi": "#FBBF24",
        "amber_bg": "rgba(245, 158, 11, 0.11)",
        "amber_border": "rgba(251, 191, 36, 0.30)",
        "teal": "#2DD4BF",
        "teal_bg": "rgba(45, 212, 191, 0.10)",
        "teal_border": "rgba(45, 212, 191, 0.30)",
        "crimson": "#FB7185",
        "crimson_bar": "linear-gradient(90deg, #E11D48 0%, #FB7185 100%)",
        "crimson_bg": "rgba(244, 63, 94, 0.11)",
        "crimson_border": "rgba(251, 113, 133, 0.28)",
        "amber_bar": "linear-gradient(90deg, #D97706 0%, #FBBF24 100%)",
        "teal_bar": "linear-gradient(90deg, #0D9488 0%, #2DD4BF 100%)",
        "surface": "linear-gradient(180deg, #15181F 0%, #101318 100%)",
        "surface_inset": "#0C0E12",
        "surface_border": "rgba(255, 255, 255, 0.095)",
        "surface_shadow": "inset 0 1px 0 rgba(255, 255, 255, 0.07), 0 16px 32px -18px rgba(0, 0, 0, 0.85)",
        "track": "rgba(255, 255, 255, 0.065)",
        "divider": "rgba(255, 255, 255, 0.085)",
        "tick": "rgba(255, 255, 255, 0.14)",
        "dag_line": "#64748B",
        "dag_hi": "#FBBF24",
    },
    "light": {
        "frame_bg": (
            "radial-gradient(660px 380px at 88% 8%, rgba(217, 119, 6, 0.085), transparent 68%),"
            "radial-gradient(480px 320px at 14% 96%, rgba(13, 148, 136, 0.075), transparent 66%),"
            "linear-gradient(180deg, #FFFFFF 0%, #F5F4F0 100%)"
        ),
        "border": "rgba(17, 24, 39, 0.14)",
        "rim": "linear-gradient(90deg, transparent 5%, rgba(217, 119, 6, 0.52) 34%, rgba(17, 24, 39, 0.14) 74%, transparent 95%)",
        "ruler": "rgba(17, 24, 39, 0.042)",
        "ink": "#111318",
        "ink_2": "#4B5563",
        "ink_3": "#6B7280",
        "amber": "#B45309",
        "amber_hi": "#D97706",
        "amber_bg": "rgba(217, 119, 6, 0.085)",
        "amber_border": "rgba(180, 83, 9, 0.28)",
        "teal": "#0F766E",
        "teal_bg": "rgba(15, 118, 110, 0.08)",
        "teal_border": "rgba(15, 118, 110, 0.28)",
        "crimson": "#BE123C",
        "crimson_bar": "linear-gradient(90deg, #9F1239 0%, #E11D48 100%)",
        "crimson_bg": "rgba(190, 18, 60, 0.075)",
        "crimson_border": "rgba(190, 18, 60, 0.24)",
        "amber_bar": "linear-gradient(90deg, #B45309 0%, #F59E0B 100%)",
        "teal_bar": "linear-gradient(90deg, #0F766E 0%, #14B8A6 100%)",
        "surface": "linear-gradient(180deg, #FFFFFF 0%, #FAF9F6 100%)",
        "surface_inset": "#EFECE5",
        "surface_border": "rgba(17, 24, 39, 0.12)",
        "surface_shadow": "inset 0 1px 0 rgba(255, 255, 255, 0.95), 0 14px 28px -18px rgba(17, 24, 39, 0.16)",
        "track": "rgba(17, 24, 39, 0.07)",
        "divider": "rgba(17, 24, 39, 0.10)",
        "tick": "rgba(17, 24, 39, 0.16)",
        "dag_line": "#9CA3AF",
        "dag_hi": "#D97706",
    },
}


def build_hero_html(theme: str) -> str:
    t = THEMES[theme]
    fonts = font_faces_css(["Sora", "Geist", "Geist Mono"])
    # Linear-scale bar widths against 430.02 ms baseline (cold PS = 100%, warm bash = 3.07% -> min 6px crisp bar, built-ins = 1.30% -> 4px crisp bar)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
{fonts}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
html, body {{
  width: 1280px; height: 420px; background: transparent;
  font-family: 'Geist', sans-serif;
  -webkit-font-smoothing: antialiased;
  font-variant-numeric: tabular-nums;
}}
.frame {{
  position: relative; width: 1280px; height: 420px;
  border-radius: 16px;
  background: {t['frame_bg']};
  background-clip: padding-box;
  border: 1px solid {t['border']};
  overflow: hidden;
  padding: 32px 40px;
  display: grid;
  grid-template-columns: 500px 1fr;
  gap: 36px;
  align-items: stretch;
}}
.frame::before {{
  content: '';
  position: absolute; top: 0; left: 0; right: 0; height: 1px;
  background: {t['rim']};
  pointer-events: none;
}}
.draft-grid {{
  position: absolute; inset: 0;
  background-image:
    linear-gradient(to right, {t['ruler']} 1px, transparent 1px),
    linear-gradient(to bottom, {t['ruler']} 1px, transparent 1px);
  background-size: 40px 40px;
  mask-image: linear-gradient(120deg, transparent 15%, rgba(0,0,0,0.8) 55%, rgba(0,0,0,0.3) 100%);
  pointer-events: none;
}}
.left {{
  position: relative; z-index: 2;
  display: flex; flex-direction: column; justify-content: space-between;
}}
.brand-row {{
  display: flex; align-items: center; gap: 12px;
}}
.mark {{
  width: 32px; height: 32px; border-radius: 8px;
  background: {t['amber_bg']};
  border: 1px solid {t['amber_border']};
  display: flex; align-items: center; justify-content: center;
  flex-shrink: 0;
}}
.eyebrow {{
  font-family: 'Geist Mono', monospace;
  font-size: 12px; font-weight: 600; letter-spacing: 0.08em;
  text-transform: uppercase; color: {t['ink_3']};
}}
.eyebrow strong {{ color: {t['amber_hi']}; font-weight: 700; }}
.title-wrap {{
  margin-top: 14px;
}}
h1 {{
  font-family: 'Sora', sans-serif;
  font-size: 42px; font-weight: 700; line-height: 1.06;
  letter-spacing: -0.035em; color: {t['ink']};
}}
h1 .accent {{ color: {t['amber_hi']}; }}
.sub {{
  margin-top: 14px;
  font-size: 15.5px; line-height: 1.52; font-weight: 400;
  color: {t['ink_2']};
  max-width: 476px;
}}
.sub code {{
  font-family: 'Geist Mono', monospace;
  font-size: 13px; font-weight: 500;
  color: {t['ink']};
  background: {t['surface_inset']};
  border: 1px solid {t['surface_border']};
  border-radius: 4px; padding: 1px 6px;
}}
.cmd-bar {{
  margin-top: 18px;
  display: inline-flex; align-items: center; gap: 10px;
  background: {t['surface_inset']};
  border: 1px solid {t['surface_border']};
  border-radius: 8px;
  padding: 8px 14px;
  font-family: 'Geist Mono', monospace;
  font-size: 12.5px; color: {t['ink']};
}}
.cmd-prompt {{ color: {t['amber_hi']}; font-weight: 700; }}
.cmd-muted {{ color: {t['ink_3']}; }}
.spec-strip {{
  display: grid; grid-template-columns: repeat(3, 1fr);
  gap: 12px;
  padding-top: 16px;
  border-top: 1px solid {t['divider']};
}}
.spec-item {{
  display: flex; flex-direction: column; gap: 4px;
}}
.spec-k {{
  font-family: 'Geist Mono', monospace;
  font-size: 11px; font-weight: 500; letter-spacing: 0.05em;
  text-transform: uppercase; color: {t['ink_3']};
}}
.spec-v {{
  font-family: 'Geist Mono', monospace;
  font-size: 14px; font-weight: 700; color: {t['ink']};
}}
.spec-v.teal {{ color: {t['teal']}; }}
.spec-v.amber {{ color: {t['amber_hi']}; }}

.right {{
  position: relative; z-index: 2;
  background: {t['surface']};
  border: 1px solid {t['surface_border']};
  border-radius: 12px;
  box-shadow: {t['surface_shadow']};
  padding: 20px 24px;
  display: flex; flex-direction: column; justify-content: space-between;
}}
.deck-head {{
  display: flex; align-items: center; justify-content: space-between;
  padding-bottom: 12px;
  border-bottom: 1px solid {t['divider']};
}}
.deck-title {{
  font-family: 'Geist Mono', monospace;
  font-size: 11.5px; font-weight: 600; letter-spacing: 0.08em;
  text-transform: uppercase; color: {t['ink_2']};
}}
.deck-tag {{
  font-family: 'Geist Mono', monospace;
  font-size: 11px; font-weight: 600;
  color: {t['amber_hi']};
  background: {t['amber_bg']};
  border: 1px solid {t['amber_border']};
  border-radius: 4px; padding: 3px 8px;
}}
.lanes {{
  display: flex; flex-direction: column; gap: 14px;
  margin-top: 14px;
}}
.lane {{
  display: grid;
  grid-template-columns: 184px 1fr 122px;
  gap: 14px; align-items: center;
}}
.lane-lbl {{
  display: flex; flex-direction: column; gap: 2px;
}}
.lane-name {{
  font-size: 13px; font-weight: 600; color: {t['ink']};
}}
.lane-meta {{
  font-family: 'Geist Mono', monospace;
  font-size: 11px; color: {t['ink_3']};
}}
.bar-track {{
  position: relative; height: 22px;
  background: {t['track']};
  border-radius: 4px;
  overflow: hidden;
}}
.bar-fill {{
  height: 100%; border-radius: 4px;
}}
.bar-fill.cold {{ width: 100%; background: {t['crimson_bar']}; }}
.bar-fill.warm {{ width: 3.1%; min-width: 10px; background: {t['amber_bar']}; }}
.bar-fill.builtin {{ width: 1.3%; min-width: 6px; background: {t['teal_bar']}; }}
.bar-val {{
  text-align: right;
  font-family: 'Geist Mono', monospace;
  font-size: 13px; font-weight: 700; color: {t['ink']};
}}
.bar-val span {{
  display: block; font-size: 11px; font-weight: 600;
}}
.bar-val .cold-txt {{ color: {t['crimson']}; }}
.bar-val .amber-txt {{ color: {t['amber_hi']}; }}
.bar-val .teal-txt {{ color: {t['teal']}; }}

.axis-row {{
  display: grid; grid-template-columns: 184px 1fr 122px;
  gap: 14px; margin-top: 6px;
}}
.axis-ticks {{
  display: flex; justify-content: space-between;
  font-family: 'Geist Mono', monospace;
  font-size: 10px; color: {t['ink_3']};
  border-top: 1px solid {t['tick']};
  padding-top: 4px;
}}

.bus-footer {{
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px solid {t['divider']};
  display: grid; grid-template-columns: 1fr 224px;
  gap: 16px; align-items: center;
}}
.dag-box {{
  background: {t['surface_inset']};
  border: 1px solid {t['surface_border']};
  border-radius: 8px;
  padding: 10px 14px;
}}
.dag-head {{
  display: flex; justify-content: space-between; align-items: center;
  margin-bottom: 8px;
}}
.dag-head-l {{
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; font-weight: 600; letter-spacing: 0.06em;
  text-transform: uppercase; color: {t['ink_2']};
}}
.dag-head-r {{
  font-family: 'Geist Mono', monospace;
  font-size: 11px; font-weight: 700; color: {t['amber_hi']};
}}
.dag-row {{
  display: flex; align-items: center; gap: 6px;
  font-family: 'Geist Mono', monospace;
  font-size: 11px; color: {t['ink']};
}}
.dag-sep {{
  color: {t['ink_3']}; font-weight: 600;
}}
.node {{
  padding: 4px 8px; border-radius: 4px;
  background: {t['surface']};
  border: 1px solid {t['surface_border']};
  font-weight: 600; white-space: nowrap;
}}
.node.dep {{
  border-color: {t['amber_border']};
  color: {t['amber_hi']};
}}
.edge-arrow {{
  color: {t['amber_hi']}; font-weight: 700;
}}
.job-box {{
  background: {t['teal_bg']};
  border: 1px solid {t['teal_border']};
  border-radius: 8px;
  padding: 10px 14px;
  display: flex; flex-direction: column; gap: 4px;
}}
.job-k {{
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; font-weight: 600; letter-spacing: 0.06em;
  text-transform: uppercase; color: {t['teal']};
}}
.job-v {{
  font-family: 'Geist Mono', monospace;
  font-size: 13px; font-weight: 700; color: {t['ink']};
}}
.job-s {{
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; color: {t['ink_2']};
}}
</style>
</head>
<body>
<div class="frame">
  <div class="draft-grid"></div>
  <div class="left">
    <div>
      <div class="brand-row">
        <div class="mark">
          <svg width="18" height="18" viewBox="0 0 18 18" fill="none">
            <path d="M2.5 4.5L7.5 9L2.5 13.5" stroke="{t['amber_hi']}" stroke-width="2" stroke-linecap="square"/>
            <path d="M9.5 5.5H15.5M9.5 9H14M9.5 12.5H15.5" stroke="{t['teal']}" stroke-width="1.8" stroke-linecap="square"/>
          </svg>
        </div>
        <div class="eyebrow"><strong>WIN32 MCP SHELL</strong> · MIT · PYTHON 3.10+</div>
      </div>
      <div class="title-wrap">
        <h1>omny-fast-shell<span class="accent">-mcp</span></h1>
        <p class="sub">
          Hidden Windows shell runtime for coding agents. Replaces cold PowerShell 5.1 spawns with warm POSIX workers, zero-spawn built-ins, <code>run_batch</code> DAGs, and Win32 Job Objects.
        </p>
        <div class="cmd-bar">
          <span class="cmd-prompt">$</span>
          <span>omny-fast-shell bench</span>
          <span class="cmd-muted">·</span>
          <span>uvx omny-fast-shell-mcp</span>
        </div>
      </div>
    </div>
    <div class="spec-strip">
      <div class="spec-item">
        <span class="spec-k">MCP Surface</span>
        <span class="spec-v">3 tools</span>
      </div>
      <div class="spec-item">
        <span class="spec-k">Log Cap</span>
        <span class="spec-v amber">&lt;= 8.2 KB</span>
      </div>
      <div class="spec-item">
        <span class="spec-k">Zero Deps</span>
        <span class="spec-v teal">Stdlib Core</span>
      </div>
    </div>
  </div>

  <div class="right">
    <div>
      <div class="deck-head">
        <span class="deck-title">Live Windows 11 Median Latency (Linear Scale)</span>
        <span class="deck-tag">omny-fast-shell bench · n=5</span>
      </div>
      <div class="lanes">
        <div class="lane">
          <div class="lane-lbl">
            <span class="lane-name">Cold PowerShell 5.1</span>
            <span class="lane-meta">default spawn tax</span>
          </div>
          <div class="bar-track"><div class="bar-fill cold"></div></div>
          <div class="bar-val">430.02 ms<span class="cold-txt">1.0x baseline</span></div>
        </div>
        <div class="lane">
          <div class="lane-lbl">
            <span class="lane-name">Warm hidden bash</span>
            <span class="lane-meta">persistent worker pool</span>
          </div>
          <div class="bar-track"><div class="bar-fill warm"></div></div>
          <div class="bar-val">13.22 ms<span class="amber-txt">32.5x faster</span></div>
        </div>
        <div class="lane">
          <div class="lane-lbl">
            <span class="lane-name">In-process built-ins</span>
            <span class="lane-meta">stat / find / grep / jq</span>
          </div>
          <div class="bar-track"><div class="bar-fill builtin"></div></div>
          <div class="bar-val">5.58 ms<span class="teal-txt">77.1x faster</span></div>
        </div>
      </div>
      <div class="axis-row">
        <div></div>
        <div class="axis-ticks">
          <span>0 ms</span><span>110 ms</span><span>220 ms</span><span>330 ms</span><span>430 ms</span>
        </div>
        <div></div>
      </div>
    </div>

    <div class="bus-footer">
      <div class="dag-box">
        <div class="dag-head">
          <span class="dag-head-l">4-Cmd DAG Batch (1 Round-Trip)</span>
          <span class="dag-head-r">21.20 ms · 90.7x</span>
        </div>
        <div class="dag-row">
          <span class="node">find_py</span>
          <span class="dag-sep">+</span>
          <span class="node">grep</span>
          <span class="dag-sep">+</span>
          <span class="node">jq</span>
          <span class="edge-arrow">-&gt;</span>
          <span class="node dep">stat_w0</span>
        </div>
      </div>
      <div class="job-box">
        <span class="job-k">Win32 Job Object</span>
        <span class="job-v">0 survivors · 0.16 ms</span>
        <span class="job-s">CREATE_SUSPENDED + NO_WINDOW</span>
      </div>
    </div>
  </div>
</div>
</body>
</html>"""


def build_bench_html(theme: str) -> str:
    t = THEMES[theme]
    fonts = font_faces_css(["Sora", "Geist", "Geist Mono"])
    # Chart 1 scale: 0 to 450 ms (exact percentage widths):
    #   430.02 / 450 = 95.56%
    #    14.71 / 450 =  3.27% (min 8px)
    #    13.22 / 450 =  2.94% (min 7px)
    #     7.72 / 450 =  1.72% (min 5px)
    #     5.58 / 450 =  1.24% (min 4px)
    # Chart 2 scale: 0 to 2000 ms (exact percentage widths):
    #  1922.97 / 2000 = 96.15%
    #    42.64 / 2000 =  2.13% (min 7px)
    #    21.20 / 2000 =  1.06% (min 4px)
    # Log compression scale: 0 to 35000 B:
    #  34977 / 35000 = 99.9%
    #   3679 / 35000 = 10.5%
    #   1422 / 35000 =  4.1%
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
{fonts}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
html, body {{
  width: 1280px; height: 600px; background: transparent;
  font-family: 'Geist', sans-serif;
  -webkit-font-smoothing: antialiased;
  font-variant-numeric: tabular-nums;
}}
.frame {{
  position: relative; width: 1280px; height: 600px;
  border-radius: 16px;
  background: {t['frame_bg']};
  background-clip: padding-box;
  border: 1px solid {t['border']};
  overflow: hidden;
  padding: 24px 32px;
  display: flex; flex-direction: column; justify-content: space-between;
}}
.frame::before {{
  content: '';
  position: absolute; top: 0; left: 0; right: 0; height: 1px;
  background: {t['rim']};
  pointer-events: none;
}}
.top-bar {{
  display: flex; justify-content: space-between; align-items: flex-end;
  gap: 20px;
  padding-bottom: 14px;
  border-bottom: 1px solid {t['divider']};
}}
.top-k {{
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; font-weight: 600; letter-spacing: 0.08em;
  text-transform: uppercase; color: {t['amber_hi']};
  margin-bottom: 4px;
}}
.top-h {{
  font-family: 'Sora', sans-serif;
  font-size: 22px; font-weight: 700; letter-spacing: -0.025em;
  color: {t['ink']}; white-space: nowrap;
}}
.top-meta {{
  font-family: 'Geist Mono', monospace;
  font-size: 11px; color: {t['ink_2']};
  background: {t['surface_inset']};
  border: 1px solid {t['surface_border']};
  border-radius: 6px; padding: 6px 12px;
  white-space: nowrap; flex-shrink: 0;
}}
.grid {{
  display: grid; grid-template-columns: 732px 1fr;
  gap: 20px; flex: 1; margin-top: 14px;
  min-height: 0;
}}
.col-left {{
  display: flex; flex-direction: column; gap: 14px;
  justify-content: space-between;
}}
.panel {{
  background: {t['surface']};
  border: 1px solid {t['surface_border']};
  border-radius: 10px;
  box-shadow: {t['surface_shadow']};
  padding: 14px 18px;
  display: flex; flex-direction: column; justify-content: space-between;
}}
.col-left .panel {{
  justify-content: flex-start;
}}
.col-left .panel.top-panel {{
  flex: 1.28;
}}
.col-left .panel.bot-panel {{
  flex: 1;
}}
.panel-head {{
  display: flex; justify-content: space-between; align-items: center;
  margin-bottom: 12px;
}}
.panel-title {{
  font-size: 13px; font-weight: 700; color: {t['ink']};
}}
.panel-sub {{
  font-family: 'Geist Mono', monospace;
  font-size: 10px; letter-spacing: 0.05em; text-transform: uppercase;
  color: {t['ink_3']};
}}
.rows {{
  display: flex; flex-direction: column; gap: 10px;
}}
.row {{
  display: grid; grid-template-columns: 200px 1fr 140px;
  gap: 12px; align-items: center;
}}
.row-name {{
  font-size: 12px; font-weight: 500; color: {t['ink_2']};
}}
.row-name strong {{ color: {t['ink']}; font-weight: 600; }}
.track {{
  height: 16px; background: {t['track']}; border-radius: 3px; overflow: hidden;
}}
.fill {{ height: 100%; border-radius: 3px; }}
.fill.c {{ background: {t['crimson_bar']}; }}
.fill.a {{ background: {t['amber_bar']}; }}
.fill.t {{ background: {t['teal_bar']}; }}
.val {{
  text-align: right;
  font-family: 'Geist Mono', monospace;
  font-size: 11.5px; font-weight: 700; color: {t['ink']};
  white-space: nowrap;
}}
.val em {{
  font-style: normal; font-size: 10.5px; margin-left: 6px; font-weight: 600;
}}
.val .c-tx {{ color: {t['crimson']}; }}
.val .a-tx {{ color: {t['amber_hi']}; }}
.val .t-tx {{ color: {t['teal']}; }}

.axis {{
  display: grid; grid-template-columns: 200px 1fr 140px;
  gap: 12px; margin-top: 10px;
}}
.panel-caption {{
  margin-top: auto; padding-top: 10px;
  border-top: 1px solid {t['divider']};
  display: flex; justify-content: space-between;
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; color: {t['ink_3']};
}}
.panel-caption strong {{ color: {t['ink_2']}; font-weight: 600; }}
.ticks {{
  display: flex; justify-content: space-between;
  font-family: 'Geist Mono', monospace;
  font-size: 10px; color: {t['ink_3']};
  border-top: 1px solid {t['tick']}; padding-top: 4px;
}}

.col-right {{
  display: flex; flex-direction: column; gap: 12px;
  justify-content: space-between;
}}
.col-right .panel {{
  padding: 12px 16px;
}}
.col-right .panel-head {{
  margin-bottom: 8px;
}}
.dag-svg-wrap {{
  background: {t['surface_inset']};
  border: 1px solid {t['surface_border']};
  border-radius: 6px; padding: 6px 10px;
}}
.dag-note {{
  margin-top: 6px;
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; color: {t['ink_2']};
  display: flex; justify-content: space-between;
}}
.digest-rows {{
  display: flex; flex-direction: column; gap: 6px;
}}
.d-row {{
  display: grid; grid-template-columns: 102px 1fr 122px;
  gap: 8px; align-items: center;
}}
.d-lbl {{
  font-family: 'Geist Mono', monospace; font-size: 11px; color: {t['ink_2']};
}}
.d-track {{
  height: 11px; background: {t['track']}; border-radius: 3px; overflow: hidden;
}}
.d-val {{
  text-align: right; font-family: 'Geist Mono', monospace;
  font-size: 11px; font-weight: 700; color: {t['ink']};
}}
.digest-foot {{
  margin-top: 7px; font-family: 'Geist Mono', monospace;
  font-size: 10.5px; color: {t['teal']};
}}
.job-steps {{
  display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px;
}}
.j-step {{
  background: {t['surface_inset']};
  border: 1px solid {t['surface_border']};
  border-radius: 6px; padding: 6px 8px;
}}
.j-step-n {{
  font-family: 'Geist Mono', monospace;
  font-size: 9.5px; font-weight: 700; color: {t['teal']};
  margin-bottom: 2px;
}}
.j-step-t {{
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; font-weight: 600; color: {t['ink']};
}}
.job-meta {{
  margin-top: 7px;
  display: flex; justify-content: space-between;
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; color: {t['ink_2']};
}}
.job-meta strong {{ color: {t['teal']}; }}

.foot-bar {{
  margin-top: 12px; padding-top: 10px;
  border-top: 1px solid {t['divider']};
  display: flex; justify-content: space-between; align-items: center;
  font-family: 'Geist Mono', monospace;
  font-size: 10.5px; color: {t['ink_3']};
}}
.foot-bar strong {{ color: {t['ink_2']}; font-weight: 600; }}
</style>
</head>
<body>
<div class="frame">
  <div class="top-bar">
    <div>
      <div class="top-k">Measured Local Hardware Telemetry · Reproducible via CLI</div>
      <div class="top-h">Latency, Parallel DAGs, Log Compression, and Containment</div>
    </div>
    <div class="top-meta">Windows 11 · Python 3.13.3 · omny-fast-shell bench --runs 5</div>
  </div>

  <div class="grid">
    <div class="col-left">
      <div class="panel top-panel">
        <div class="panel-head">
          <span class="panel-title">Single Operation Median Latency (p50)</span>
          <span class="panel-sub">Linear scale · 0 to 450 ms</span>
        </div>
        <div class="rows">
          <div class="row">
            <span class="row-name"><strong>Cold PowerShell 5.1</strong></span>
            <div class="track"><div class="fill c" style="width: 95.56%;"></div></div>
            <div class="val">430.02 ms<em class="c-tx">1.0x</em></div>
          </div>
          <div class="row">
            <span class="row-name">Built-in grep (12-file dir)</span>
            <div class="track"><div class="fill t" style="width: 3.27%; min-width: 8px;"></div></div>
            <div class="val">14.71 ms<em class="t-tx">29.2x</em></div>
          </div>
          <div class="row">
            <span class="row-name"><strong>Warm hidden bash</strong></span>
            <div class="track"><div class="fill a" style="width: 2.94%; min-width: 7px;"></div></div>
            <div class="val">13.22 ms<em class="a-tx">32.5x</em></div>
          </div>
          <div class="row">
            <span class="row-name">Built-in find (--ext py)</span>
            <div class="track"><div class="fill t" style="width: 1.72%; min-width: 5px;"></div></div>
            <div class="val">7.72 ms<em class="t-tx">55.7x</em></div>
          </div>
          <div class="row">
            <span class="row-name"><strong>Built-ins p50</strong> (stat/jq/outline)</span>
            <div class="track"><div class="fill t" style="width: 1.24%; min-width: 4px;"></div></div>
            <div class="val">5.58 ms<em class="t-tx">77.1x</em></div>
          </div>
        </div>
        <div class="axis">
          <div></div>
          <div class="ticks"><span>0 ms</span><span>150 ms</span><span>300 ms</span><span>450 ms</span></div>
          <div></div>
        </div>
        <div class="panel-caption">
          <span>Breakdown p50: <strong>outline</strong> 3.51 ms · <strong>jq</strong> 3.65 ms · <strong>stat</strong> 5.58 ms</span>
          <span>Worker cold init: <strong>55.5 ms</strong> (once)</span>
        </div>
      </div>

      <div class="panel bot-panel">
        <div class="panel-head">
          <span class="panel-title">4-Command Repo Workflow (1 Round-Trip DAG vs Sequential Cold Spawns)</span>
          <span class="panel-sub">Linear scale · 0 to 2,000 ms</span>
        </div>
        <div class="rows">
          <div class="row">
            <span class="row-name"><strong>4x Cold PowerShell 5.1</strong> (seq)</span>
            <div class="track"><div class="fill c" style="width: 96.15%;"></div></div>
            <div class="val">1,922.97 ms<em class="c-tx">1.0x</em></div>
          </div>
          <div class="row">
            <span class="row-name"><strong>4-cmd DAG</strong> (warm bash pool)</span>
            <div class="track"><div class="fill a" style="width: 2.13%; min-width: 7px;"></div></div>
            <div class="val">42.64 ms<em class="a-tx">45.1x</em></div>
          </div>
          <div class="row">
            <span class="row-name"><strong>4-cmd DAG</strong> (built-ins + edge)</span>
            <div class="track"><div class="fill t" style="width: 1.06%; min-width: 5px;"></div></div>
            <div class="val">21.20 ms<em class="t-tx">90.7x</em></div>
          </div>
        </div>
        <div class="axis">
          <div></div>
          <div class="ticks"><span>0 ms</span><span>500 ms</span><span>1,000 ms</span><span>1,500 ms</span><span>2,000 ms</span></div>
          <div></div>
        </div>
        <div class="panel-caption">
          <span>Workload: <strong>find_py</strong> + <strong>grep_err</strong> + <strong>parse_cfg</strong> -&gt; <strong>stat_w0</strong></span>
          <span>Max batch cap: <strong>16 commands / call</strong></span>
        </div>
      </div>
    </div>

    <div class="col-right">
      <div class="panel">
        <div class="panel-head">
          <span class="panel-title">Topological DAG Scheduler</span>
          <span class="panel-sub">run_batch · up to 16 cmds</span>
        </div>
        <div class="dag-svg-wrap">
          <svg width="410" height="72" viewBox="0 0 410 72" fill="none">
            <rect x="2" y="2" width="110" height="20" rx="4" fill="{t['surface_inset']}" stroke="{t['surface_border']}"/>
            <text x="12" y="16" fill="{t['ink']}" font-family="Geist Mono" font-size="10.5" font-weight="600">find_py</text>
            <rect x="2" y="26" width="110" height="20" rx="4" fill="{t['surface_inset']}" stroke="{t['surface_border']}"/>
            <text x="12" y="40" fill="{t['ink']}" font-family="Geist Mono" font-size="10.5" font-weight="600">grep_err</text>
            <rect x="2" y="50" width="110" height="20" rx="4" fill="{t['surface_inset']}" stroke="{t['surface_border']}"/>
            <text x="12" y="64" fill="{t['ink']}" font-family="Geist Mono" font-size="10.5" font-weight="600">parse_cfg</text>
            <path d="M112 12 H234" stroke="{t['dag_hi']}" stroke-width="1.6"/>
            <path d="M229 8 L235 12 L229 16" stroke="{t['dag_hi']}" stroke-width="1.6" stroke-linecap="square"/>
            <path d="M112 36 H210" stroke="{t['dag_line']}" stroke-width="1.2" stroke-dasharray="3 3"/>
            <path d="M112 60 H210" stroke="{t['dag_line']}" stroke-width="1.2" stroke-dasharray="3 3"/>
            <rect x="238" y="2" width="166" height="20" rx="4" fill="{t['amber_bg']}" stroke="{t['amber_border']}"/>
            <text x="248" y="16" fill="{t['amber_hi']}" font-family="Geist Mono" font-size="10.5" font-weight="700">stat_w0 (depends)</text>
            <text x="238" y="41" fill="{t['ink_3']}" font-family="Geist Mono" font-size="10.5">Kahn acyclicity check</text>
            <text x="238" y="59" fill="{t['ink_3']}" font-family="Geist Mono" font-size="10.5">fail_fast &amp; skip cascade</text>
          </svg>
        </div>
        <div class="dag-note">
          <span>Wave 0: 3 parallel workers</span>
          <span>1 MCP round-trip</span>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <span class="panel-title">Diagnostic-First Log Digest</span>
          <span class="panel-sub">650-line build log</span>
        </div>
        <div class="digest-rows">
          <div class="d-row">
            <span class="d-lbl">Raw log</span>
            <div class="d-track"><div class="fill c" style="width: 100%;"></div></div>
            <div class="d-val">34,977 B</div>
          </div>
          <div class="d-row">
            <span class="d-lbl">smart_digest</span>
            <div class="d-track"><div class="fill a" style="width: 10.5%;"></div></div>
            <div class="d-val">3,679 B (-89.5%)</div>
          </div>
          <div class="d-row">
            <span class="d-lbl">FTS5 query</span>
            <div class="d-track"><div class="fill t" style="width: 4.1%;"></div></div>
            <div class="d-val">1,422 B (-95.9%)</div>
          </div>
        </div>
        <div class="digest-foot">Buried L420 AssertionError preserved · PEM/keys masked</div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <span class="panel-title">Atomic Win32 Process Containment</span>
          <span class="panel-sub">Zero orphan leaks</span>
        </div>
        <div class="job-steps">
          <div class="j-step">
            <div class="j-step-n">01 SPAWN</div>
            <div class="j-step-t">SUSPENDED</div>
          </div>
          <div class="j-step">
            <div class="j-step-n">02 BIND</div>
            <div class="j-step-t">JOB OBJECT</div>
          </div>
          <div class="j-step">
            <div class="j-step-n">03 CLOSE</div>
            <div class="j-step-t">KILL TREE</div>
          </div>
        </div>
        <div class="job-meta">
          <span>Parent + grandchild test: <strong>0 survivors</strong></span>
          <span>Teardown: <strong>0.16 ms</strong></span>
        </div>
      </div>
    </div>
  </div>

  <div class="foot-bar">
    <span><strong>3-tool MCP surface:</strong> run · run_batch · session (SDK or zero-dep stdlib JSON-RPC 2.0)</span>
    <span><strong>Security:</strong> 36-key env allowlist · handle-verified file reads · CREATE_NO_WINDOW</span>
  </div>
</div>
</body>
</html>"""


def _verify_page_layout(page, expected_fonts: list[str], w: int, h: int, label: str) -> None:
    report = page.evaluate(
        """async ({ expectedFonts, w, h }) => {
          await document.fonts.ready;
          const loaded = new Set();
          for (const f of document.fonts) {
            if (f.status === 'loaded') {
              loaded.add(f.family.replace(/^['"]|['"]$/g, ''));
            }
          }
          const missingFonts = expectedFonts.filter(name => !loaded.has(name));
          const frame = document.querySelector('.frame');
          const fr = frame.getBoundingClientRect();
          const overflowY = frame.scrollHeight - frame.clientHeight;
          const overflowX = frame.scrollWidth - frame.clientWidth;
          const violations = [];
          for (const el of frame.querySelectorAll('*')) {
            const st = getComputedStyle(el);
            if (st.position === 'absolute' || st.display === 'none' || st.visibility === 'hidden') continue;
            if (el.tagName.toLowerCase() === 'svg' || el.closest('svg')) continue;
            const r = el.getBoundingClientRect();
            if (r.width === 0 || r.height === 0) continue;
            if (r.right > fr.right + 1.5 || r.bottom > fr.bottom + 1.5 || r.left < fr.left - 1.5 || r.top < fr.top - 1.5) {
              violations.push({
                tag: el.tagName,
                cls: el.className,
                text: (el.textContent || '').trim().slice(0, 40),
                rect: { l: r.left, t: r.top, r: r.right, b: r.bottom },
                frame: { l: fr.left, t: fr.top, r: fr.right, b: fr.bottom },
              });
            }
          }
          return {
            missingFonts,
            frameW: Math.round(fr.width),
            frameH: Math.round(fr.height),
            overflowX,
            overflowY,
            violations,
          };
        }""",
        {"expectedFonts": expected_fonts, "w": w, "h": h},
    )
    if report["missingFonts"]:
        raise RuntimeError(f"{label}: missing loaded fonts: {report['missingFonts']}")
    if report["frameW"] != w or report["frameH"] != h:
        raise RuntimeError(f"{label}: frame size {report['frameW']}x{report['frameH']} != {w}x{h}")
    if report["overflowX"] > 1 or report["overflowY"] > 1:
        raise RuntimeError(f"{label}: frame overflow x={report['overflowX']} y={report['overflowY']}")
    if report["violations"]:
        raise RuntimeError(f"{label}: clipping/overflow violations: {report['violations'][:5]}")


def _launch_browser(p):
    for channel in ("chrome", "msedge", None):
        try:
            kwargs = {"headless": True}
            if channel is not None:
                kwargs["channel"] = channel
            return p.chromium.launch(**kwargs)
        except Exception:
            continue
    return p.chromium.launch(headless=True)


def render_all(*, qa_dir: Path | None = None) -> list[Path]:
    specs = [
        ("hero-dark.png", build_hero_html("dark"), 1280, 420),
        ("hero-light.png", build_hero_html("light"), 1280, 420),
        ("bench-dark.png", build_bench_html("dark"), 1280, 600),
        ("bench-light.png", build_bench_html("light"), 1280, 600),
    ]
    written: list[Path] = []
    with sync_playwright() as p:
        browser = _launch_browser(p)
        try:
            for filename, html, w, h in specs:
                ctx = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=2)
                page = ctx.new_page()
                page.set_content(html, wait_until="load")
                _verify_page_layout(page, ["Sora", "Geist", "Geist Mono"], w, h, filename)
                out_path = ASSETS_DIR / filename
                page.screenshot(path=str(out_path), omit_background=True, full_page=False)
                written.append(out_path)
                ctx.close()
        finally:
            browser.close()

    if qa_dir is not None:
        _build_8x_qa_sheet(qa_dir)
    return written


def _build_8x_qa_sheet(qa_dir: Path) -> None:
    """Composite corner and baseline crops at 8x nearest-neighbor over simulated GitHub Dark and Light backgrounds."""
    from PIL import Image

    qa_dir.mkdir(parents=True, exist_ok=True)
    targets = [
        ("hero-dark.png", (13, 17, 23, 255)),
        ("hero-light.png", (255, 255, 255, 255)),
        ("bench-dark.png", (13, 17, 23, 255)),
        ("bench-light.png", (255, 255, 255, 255)),
    ]
    for name, bg_rgba in targets:
        im = Image.open(ASSETS_DIR / name).convert("RGBA")
        bg = Image.new("RGBA", im.size, bg_rgba)
        comp = Image.alpha_composite(bg, im).convert("RGB")
        w, h = comp.size
        # 4 corners (48x48 @2x -> 384x384 at 8x) + header icon/title join (160x64 @2x -> 640x256 at 4x)
        crops = [
            ("tl", comp.crop((0, 0, 52, 52)).resize((416, 416), Image.Resampling.NEAREST)),
            ("tr", comp.crop((w - 52, 0, w, 52)).resize((416, 416), Image.Resampling.NEAREST)),
            ("bl", comp.crop((0, h - 52, 52, h)).resize((416, 416), Image.Resampling.NEAREST)),
            ("br", comp.crop((w - 52, h - 52, w, h)).resize((416, 416), Image.Resampling.NEAREST)),
        ]
        sheet = Image.new("RGB", (416 * 4 + 24, 416 + 16), (40, 44, 52))
        for idx, (_, c) in enumerate(crops):
            sheet.paste(c, (8 + idx * (416 + 4), 8))
        sheet.save(qa_dir / f"qa_8x_{name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Render dual-theme README visuals.")
    parser.add_argument("--qa-dir", default="", help="Optional temporary directory for 8x optical QA contact sheets")
    args = parser.parse_args()
    paths = render_all(qa_dir=Path(args.qa_dir) if args.qa_dir else None)
    for p in paths:
        print(f"rendered: {p.name} ({p.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
