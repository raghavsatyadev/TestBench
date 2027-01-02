"""Automatic UI & accessibility audit for Android UI dumps and Playwright web pages."""

from __future__ import annotations

import html
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from testbench.audit.uia_audit import run_desktop_uia_audit
from testbench.models import A11yAuditResult, A11yIssue

_MAX_ISSUES = 25
_MAX_CONTRAST_NODES = 20
_SYSTEM_WINDOW_IDS = ("navigation_bar_frame", "status_bar_container", "status_bar_launch_animation_container")
_LABELLED_CLASSES = ("Button", "ImageButton", "ImageView", "CheckBox", "Switch")
# AndroidWorld `get_ui` text tree (same line format as drivers/android_steps.py): top-left x,y and WxH in dp
_AW_HEADER_RE = re.compile(r"^Screen (\d+)x(\d+) dp, (\d+) dpi")
_AW_LINE_RE = re.compile(r"^( *)\[\d+\] (.*)@(-?\d+),(-?\d+) (\d+)x(\d+)(.*)$")
_AW_QUOTED_RE = re.compile(r'([\w-]+=)?"((?:[^"\\]|\\.)*)"')
_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_AXE_RULE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def redact_a11y_result(a11y: A11yAuditResult) -> None:
    """Strip on-screen labels and DOM selectors from accessibility issues on private flows."""
    for issue in a11y.issues:
        if issue.rule == "axe_violation":
            tok = issue.node_summary.split(None, 1)[0] if issue.node_summary else ""
            if not _AXE_RULE_ID_RE.match(tok):
                msg_tok = issue.message.split(":", 1)[0].strip() if issue.message else ""
                tok = msg_tok if _AXE_RULE_ID_RE.match(msg_tok) else ""
            issue.node_summary = tok
            issue.message = tok or "axe_violation"
            continue
        if issue.node_summary and '"' in issue.node_summary:
            issue.node_summary = issue.node_summary.split('"', 1)[0].strip()
        if issue.message and '"' in issue.message:
            issue.message = issue.message.split('"', 1)[0].strip()


@dataclass
class _Node:
    cls: str = ""
    text: str = ""
    desc: str = ""
    res_id: str = ""
    rect: tuple[float, float, float, float] = (0, 0, 0, 0)  # px: x1, y1, x2, y2
    clickable: bool = False
    checkable: bool = False
    enabled: bool = True
    children: list[_Node] = field(default_factory=list)

    @property
    def width(self) -> float:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> float:
        return self.rect[3] - self.rect[1]

    @property
    def visible(self) -> bool:
        return self.width > 0 and self.height > 0

    def has_label(self) -> bool:
        return bool(self.text or self.desc) or any(c.has_label() for c in self.children)

    def walk(self) -> Iterator[_Node]:
        yield self
        for child in self.children:
            yield from child.walk()

    def bounds(self) -> str:
        x1, y1, x2, y2 = (round(v) for v in self.rect)
        return f"[{x1},{y1}][{x2},{y2}]"

    def summary(self) -> str:
        name = self.cls or "View"
        if self.res_id:
            name += f" #{self.res_id}"
        label = self.text or self.desc
        if label:
            name += f' "{label[:40]}"'
        return name if self.res_id or label else f"{name} {self.bounds()}"


def _result(issues: list[A11yIssue], checked: int) -> A11yAuditResult:
    """Dedupe, order (errors first, then round-robin across rules), cap, and count the listed issues."""
    seen: set[tuple[str, str]] = set()
    per_rule: dict[str, int] = {}
    ranked: list[tuple[int, int, int, A11yIssue]] = []
    for order, issue in enumerate(issues):
        key = (issue.rule, issue.node_summary)
        if key in seen:
            continue
        seen.add(key)
        per_rule[issue.rule] = per_rule.get(issue.rule, 0) + 1
        severity = {"error": 0, "warning": 1, "info": 2}[issue.severity]
        ranked.append((severity, per_rule[issue.rule], order, issue))
    kept = [r[3] for r in sorted(ranked, key=lambda r: r[:3])[:_MAX_ISSUES]]
    return A11yAuditResult(
        status="ISSUES_FOUND" if kept else "OK",
        checked_nodes=checked,
        error_count=sum(i.severity == "error" for i in kept),
        warning_count=sum(i.severity == "warning" for i in kept),
        issues=kept,
    )


def merge_a11y_results(results: list[A11yAuditResult]) -> A11yAuditResult:
    """Combine accessibility audit snapshots across multiple navigated web/UI states."""
    active = [r for r in results if r.status != "SKIPPED"]
    if not active:
        return A11yAuditResult(status="SKIPPED")
    return _result([iss for r in active for iss in r.issues], sum(r.checked_nodes for r in active))


def _issue(rule: str, message: str, node: _Node) -> A11yIssue:
    return A11yIssue(rule=rule, message=message, node_summary=node.summary(), bounds=node.bounds())


# --- Android dump parsing -------------------------------------------------------------------------


def _from_xml(elem: ET.Element) -> _Node | None:
    attrs = elem.attrib
    res_id = (attrs.get("resource-id") or "").split("/")[-1]
    if attrs.get("package") == "com.android.systemui" or res_id in _SYSTEM_WINDOW_IDS:
        return None
    if attrs.get("visible-to-user") == "false":
        return None
    match = _BOUNDS_RE.search(attrs.get("bounds", ""))
    return _Node(
        cls=(attrs.get("class") or "").split(".")[-1],
        text=(attrs.get("text") or attrs.get("hint") or "").strip(),
        desc=(attrs.get("content-desc") or "").strip(),
        res_id=res_id,
        rect=tuple(map(int, match.groups())) if match else (0, 0, 0, 0),
        clickable=attrs.get("clickable") == "true" or attrs.get("long-clickable") == "true",
        checkable=attrs.get("checkable") == "true",
        enabled=attrs.get("enabled") != "false",
        children=[n for n in (_from_xml(c) for c in elem.findall("node")) if n],
    )


def _parse_aw(text: str) -> tuple[list[_Node], float, float, int] | None:
    lines = text.splitlines()
    header = _AW_HEADER_RE.match(lines[0]) if lines else None
    if not header:
        return None
    screen_w, screen_h, dpi = (int(v) for v in header.groups())
    scale = dpi / 160
    roots: list[_Node] = []
    stack: list[tuple[int, _Node]] = []
    skip_window = False
    for line in lines[1:]:
        match = _AW_LINE_RE.match(line)
        if not match:
            continue
        indent, head, x, y, w, h, flags = match.groups()
        bare = _AW_QUOTED_RE.sub("", head)
        res = re.search(r"#(\S+)", bare)
        res_id = res.group(1) if res else ""
        if not indent:
            skip_window = res_id in _SYSTEM_WINDOW_IDS
        if skip_window:
            continue
        labels = {key: value.replace('\\"', '"').strip() for key, value in _AW_QUOTED_RE.findall(head)}
        words = bare.split()
        flag_set = set(flags.split())
        cls = words[0] if words and not words[0].startswith("#") else ""
        node = _Node(
            cls=cls,
            text=labels.get("") or labels.get("hint=") or "",
            desc=labels.get("desc=", ""),
            res_id=res_id,
            rect=(int(x) * scale, int(y) * scale, (int(x) + int(w)) * scale, (int(y) + int(h)) * scale),
            clickable=bool(flag_set & {"tap", "long"}),
            checkable=cls in ("CheckBox", "Switch", "RadioButton"),
        )
        while stack and stack[-1][0] >= len(indent):
            stack.pop()
        (stack[-1][1].children if stack else roots).append(node)
        stack.append((len(indent), node))
    return roots, screen_w * scale, screen_h * scale, dpi


def _parse_dump(path: Path, dpi: int) -> tuple[list[_Node], float, float, int] | None:
    """(roots, screen_w_px, screen_h_px, dpi); format is detected from content, not the file name."""
    text = path.read_text(encoding="utf-8", errors="replace").lstrip("﻿ \r\n\t")
    if text.startswith("&lt;"):
        text = html.unescape(text)
    if not text.startswith("<"):
        return _parse_aw(html.unescape(text))
    end = text.rfind("</hierarchy>")
    if end >= 0:
        text = text[: end + len("</hierarchy>")]
    tree = ET.fromstring(text.encode("utf-8"))
    roots = [n for n in (_from_xml(c) for c in tree.findall("node")) if n]
    width = max((r.rect[2] for r in roots), default=0)
    height = max((r.rect[3] for r in roots), default=0)
    return roots, width, height, dpi


# --- Android rules --------------------------------------------------------------------------------


def _luminance(rgb: bytes) -> float:
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2])


def _contrast_ratio(crop: Any) -> float:
    """Median pixel = background; foreground = whichever tail (3rd/97th percentile) stands out more."""
    if crop.width * crop.height > 6000:
        factor = (6000 / (crop.width * crop.height)) ** 0.5
        crop = crop.resize((max(1, int(crop.width * factor)), max(1, int(crop.height * factor))), 0)
    data = crop.tobytes()
    lums = sorted(_luminance(data[i : i + 3]) for i in range(0, len(data), 3))
    low, mid, high = (lums[int((len(lums) - 1) * q)] for q in (0.03, 0.5, 0.97))
    return max((mid + 0.05) / (low + 0.05), (high + 0.05) / (mid + 0.05))


def _contrast_issues(nodes: list[_Node], image: Any, screen_w: float, dp: float) -> list[A11yIssue]:
    scale = image.width / screen_w
    issues: list[A11yIssue] = []
    sampled = 0
    disabled = {id(child) for node in nodes if not node.enabled for child in node.walk()}  # WCAG exempt
    for node in nodes:
        if sampled >= _MAX_CONTRAST_NODES:
            break
        if id(node) in disabled or not node.text or node.width < 8 * dp or not 8 * dp <= node.height <= 200 * dp:
            continue
        x1, y1, x2, y2 = (int(v * scale) for v in node.rect)
        box = (max(x1, 0), max(y1, 0), min(x2, image.width), min(y2, image.height))
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            continue
        sampled += 1
        ratio = _contrast_ratio(image.crop(box))
        needed = 3.0 if node.height / dp >= 40 else 4.5
        # Below 1.5:1 nothing is legible: the text is covered, blurred or offscreen, not merely faint.
        if 1.5 <= ratio < needed:
            issues.append(_issue("low_contrast", f"Estimated text contrast {ratio:.1f}:1 (needs {needed}:1)", node))
    return issues


def _overlap_issues(siblings: list[_Node], screen_area: float) -> list[A11yIssue]:
    # Near-full-screen clickables are scrims/backgrounds, not competing targets.
    targets = [n for n in siblings if n.clickable and n.visible and n.width * n.height < 0.8 * screen_area]
    issues: list[A11yIssue] = []
    for i, a in enumerate(targets):
        for b in targets[i + 1 :]:
            w = min(a.rect[2], b.rect[2]) - max(a.rect[0], b.rect[0])
            h = min(a.rect[3], b.rect[3]) - max(a.rect[1], b.rect[1])
            if w > 0 and h > 0 and w * h > 0.3 * min(a.width * a.height, b.width * b.height):
                issues.append(_issue("clipped_or_overlap", f"Clickable area overlaps {b.summary()}", a))
    return issues


def audit_android_ui(
    ui_dump_path: Path | None, screenshot_path: Path | None = None, dpi: int = 440
) -> A11yAuditResult:
    """Audit a uiautomator XML or AndroidWorld dp text dump; SKIPPED when it is missing or unreadable."""
    try:
        if not ui_dump_path or not Path(ui_dump_path).is_file():
            return A11yAuditResult(status="SKIPPED")
        parsed = _parse_dump(Path(ui_dump_path), dpi)
        if not parsed or parsed[1] <= 0 or parsed[2] <= 0:
            return A11yAuditResult(status="SKIPPED")
        roots, screen_w, screen_h, dpi = parsed

        image = None
        if screenshot_path and Path(screenshot_path).is_file():
            try:
                from PIL import Image

                image = Image.open(screenshot_path).convert("RGB")
                # A full-resolution screenshot is the true screen size (dialog roots are smaller).
                if image.width >= screen_w * 0.95 and image.height >= screen_h * 0.95:
                    screen_w, screen_h = image.width, image.height
                elif abs(image.width / image.height - screen_w / screen_h) > 0.03 * screen_w / screen_h:
                    image = None  # not a picture of this screen (e.g. a contact sheet)
            except Exception:
                image = None

        nodes = [n for root in roots for n in root.walk() if n.visible]
        if not nodes:
            return A11yAuditResult(status="SKIPPED")
        dp = dpi / 160
        issues: list[A11yIssue] = []
        for node in nodes:
            if node.clickable:
                w_dp, h_dp = node.width / dp, node.height / dp
                # 0.5dp slack absorbs px<->dp rounding
                if min(w_dp, h_dp) >= 4 and min(w_dp, h_dp) < 47.5:
                    message = f"Touch target {w_dp:.0f}x{h_dp:.0f}dp is below 48x48dp"
                    issues.append(_issue("touch_target", message, node))
            widget = node.cls in _LABELLED_CLASSES or not node.children
            if (node.clickable or node.checkable) and widget and not node.has_label():
                issues.append(_issue("missing_label", "No text or content description", node))
            x1, y1, x2, y2 = node.rect
            if x1 < -2 * dp or y1 < -2 * dp or x2 > screen_w + 2 * dp or y2 > screen_h + 2 * dp:
                issues.append(_issue("clipped_or_overlap", "Bounds extend past the screen edge", node))
        for siblings in [roots] + [n.children for n in nodes]:
            issues += _overlap_issues(siblings, screen_w * screen_h)
        if image is not None:
            issues += _contrast_issues(nodes, image, screen_w, dp)
        return _result(issues, len(nodes))
    except Exception:
        return A11yAuditResult(status="SKIPPED")


# --- Web ------------------------------------------------------------------------------------------

_WEB_AUDIT_JS = r"""
async () => {
  const issues = [];
  const add = (rule, message, el, severity = 'warning') => {
    const r = el.getBoundingClientRect();
    const id = el.id ? '#' + el.id : [...el.classList].slice(0, 2).map(c => '.' + c).join('');
    const text = el === document.documentElement || el === document.body ? '' : el.innerText;
    const label = (text || el.getAttribute('aria-label') || el.getAttribute('src') || '')
      .replace(/\s+/g, ' ').trim().slice(0, 40);
    issues.push({rule, severity, message, node_summary: el.tagName.toLowerCase() + id + (label ? ` "${label}"` : ''),
      bounds: `[${Math.round(r.left)},${Math.round(r.top)}][${Math.round(r.right)},${Math.round(r.bottom)}]`});
  };
  const shown = el => {
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1 && !el.closest('[aria-hidden="true"],[inert]')
      && el.checkVisibility({opacityProperty: true, visibilityProperty: true});
  };
  let axeResult = null;
  if (window.axe) {
    try { axeResult = await window.axe.run(document); } catch (e) {}
  }
  const all = [...document.querySelectorAll('body *')];
  if (!document.documentElement.getAttribute('lang'))
    add('missing_label', 'Document has no html[lang]', document.documentElement);
  const named = el => [el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('alt'),
      el.getAttribute('placeholder'), el.textContent,
      el.tagName === 'INPUT' && ['button', 'submit', 'reset'].includes(el.type) ? el.value || el.type : '',
      (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(i => document.getElementById(i)?.textContent || '').join(''),
      [...(el.labels || [])].map(l => l.textContent).join(''),
      [...el.querySelectorAll('img[alt],[aria-label],svg title')]
        .map(c => c.getAttribute('alt') || c.getAttribute('aria-label') || c.textContent).join('')
    ].some(v => v && String(v).trim());
  for (const img of document.querySelectorAll('img:not([alt])'))
    if (shown(img) && !['presentation', 'none'].includes(img.getAttribute('role')))
      add('missing_label', 'Image has no alt attribute', img);
  const controls = 'a[href],button,input:not([type="hidden"]),select,textarea,[role="button"],[role="link"],[role="tab"],[role="switch"],[role="checkbox"]';
  for (const el of document.querySelectorAll(controls)) {
    if (!shown(el)) continue;
    if (!named(el)) add('missing_label', 'Control has no accessible name', el);
    if (el.tagName === 'A' && getComputedStyle(el).display === 'inline') continue;  // inline text links are exempt
    const boxed = ['checkbox', 'radio'].includes(el.type) && el.labels && el.labels[0] || el;
    const r = boxed.getBoundingClientRect();
    if (r.width < 43.5 || r.height < 43.5)
      add('touch_target', `Target ${Math.round(r.width)}x${Math.round(r.height)}px is below 44x44px`, el);
  }
  // A canvas round-trip turns any CSS color syntax (oklch, color(), hsl) into sRGB bytes.
  const ctx = Object.assign(document.createElement('canvas'), {width: 1, height: 1})
    .getContext('2d', {willReadFrequently: true});
  const rgba = color => {
    ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1);
    const d = ctx.getImageData(0, 0, 1, 1).data;
    return [d[0], d[1], d[2], d[3] / 255];
  };
  const blend = (top, base) => [0, 1, 2].map(i => top[i] * top[3] + base[i] * (1 - top[3]));
  const lum = c => {
    const [r, g, b] = c.map(v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const rootStyle = getComputedStyle(document.documentElement);
  const schemeFor = el => {
    const cs = (getComputedStyle(el).colorScheme || rootStyle.colorScheme || '').toLowerCase();
    const dark = document.documentElement.dataset.theme === 'dark'
      || cs === 'dark'
      || (cs.includes('dark') && !cs.includes('light'))
      || (cs.includes('dark') && cs.includes('light') && matchMedia('(prefers-color-scheme: dark)').matches);
    return dark ? [0, 0, 0] : [255, 255, 255];
  };
  const COLOR_TOK = /rgba?\([^)]+\)|oklch\([^)]+\)|oklab\([^)]+\)|hsla?\([^)]+\)|color\([^)]+\)|#[0-9a-fA-F]{3,8}/;
  const background = el => {
    const layers = [];
    for (let n = el; n; n = n.parentElement) {
      const s = getComputedStyle(n);
      const c = rgba(s.backgroundColor);
      const bgImg = s.backgroundImage;
      if (bgImg && bgImg !== 'none') {
        if (bgImg.includes('url(') && c[3] < 1) return null;
        if (c[3] === 0) {
          const m = bgImg.match(COLOR_TOK);
          if (m) {
            const gc = rgba(m[0]);
            if (gc[3] >= 0.5) {
              layers.push(gc);
              if (gc[3] >= 1) break;
              continue;
            }
          }
        }
      }
      if (c[3] > 0) layers.push(c);
      if (c[3] >= 1) break;
    }
    return layers.reverse().reduce((base, layer) => blend(layer, base), schemeFor(el));
  };
  let sampled = 0;
  for (const el of all) {
    if (sampled >= 300) break;
    if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) continue;
    if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'OPTION'].includes(el.tagName) || el.closest(':disabled') || !shown(el)) continue;
    sampled++;
    const s = getComputedStyle(el), bg = background(el);
    if (!bg || s.backgroundClip === 'text') continue;
    const a = lum(blend(rgba(s.color), bg)), b = lum(bg);
    const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    const size = parseFloat(s.fontSize);
    const needed = size >= 24 || (size >= 18.66 && Number(s.fontWeight) >= 700) ? 3 : 4.5;
    if (ratio < needed) add('low_contrast', `Text contrast ${ratio.toFixed(2)}:1 (needs ${needed}:1)`, el);
  }
  if (axeResult) {
    const kept = issues.filter(i => i.rule === 'touch_target');
    for (const v of axeResult.violations)
      for (const n of v.nodes.slice(0, 5))
        kept.push({rule: 'axe_violation', severity: ['critical', 'serious'].includes(v.impact) ? 'error' : 'warning',
          message: `${v.id}: ${v.help}`, node_summary: `${v.id} ${n.target.join(' ')}`, bounds: ''});
    return {checked: all.length, issues: kept};
  }
  return {checked: all.length, issues};
}
"""


def _local_axe() -> Path | None:
    candidates = [os.environ.get("TESTBENCH_AXE_JS")]
    for base in (Path.cwd(), Path(__file__).resolve().parents[3]):
        candidates.append(str(base / "node_modules" / "axe-core" / "axe.min.js"))
    return next((Path(c) for c in candidates if c and Path(c).is_file()), None)


def audit_web_page(page: Any) -> A11yAuditResult:
    """Audit a live Playwright page (axe-core if available, else built-in checks). Never raises."""
    try:
        axe = _local_axe()
        if axe:
            try:
                if not page.evaluate("Boolean(window.axe)"):
                    page.add_script_tag(path=str(axe))
            except Exception:
                pass  # CSP may block injection; the built-in checks still run
        data = page.evaluate(_WEB_AUDIT_JS)
        return _result([A11yIssue(**i) for i in data["issues"]], data["checked"])
    except Exception:
        return A11yAuditResult(status="SKIPPED")


def audit_desktop_uia(state: dict[str, Any] | None) -> A11yAuditResult:
    """Audit a cua-driver `get_window_state(tree_format='elements')` UIA snapshot."""
    return run_desktop_uia_audit(state, _result)
