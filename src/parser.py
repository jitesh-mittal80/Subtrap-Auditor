"""Input parsing: HTML/plain-text detection, text normalisation, section
splitting and deterministic DOM dark-pattern signal extraction.

No LLM is involved here. The signals produced are handed to the investigator
as *hints*; the investigator's claims are still verified downstream.
"""
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from bs4 import BeautifulSoup, NavigableString, Tag

# --------------------------------------------------------------------------- #
# Detection & plain-text normalisation
# --------------------------------------------------------------------------- #

_HTML_TAG_RE = re.compile(
    r"</?(?:html|head|body|div|span|p|form|input|button|label|a|ul|ol|li|h[1-6]|table|"
    r"tr|td|small|section|footer|header|select|option|fieldset|legend|img|br|style)\b[^>]*>",
    re.IGNORECASE,
)


def detect_html(text: str) -> bool:
    """Return True if ``text`` looks like an HTML document or snippet."""
    if re.match(r"\s*(?:<!doctype\s+html|<html)", text or "", re.IGNORECASE):
        return True
    return len(_HTML_TAG_RE.findall(text or "")) >= 2


def normalize_text(text: str) -> str:
    """Normalise whitespace while preserving line / paragraph structure."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"[\t\f\v ]+", " ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# --------------------------------------------------------------------------- #
# Sections & chunking
# --------------------------------------------------------------------------- #


def _is_header(line: str) -> bool:
    s = line.strip()
    if not s or len(s) > 90:
        return False
    if re.match(r"^#{1,6}\s+\S", s):
        return True
    if re.match(r"^(section|article)\s+\d+", s, re.IGNORECASE):
        return True
    if re.match(r"^\d+(?:\.\d+)*[.)]?\s+[A-Z][^.!?]{2,80}$", s):
        return True
    letters = re.sub(r"[^A-Za-z]", "", s)
    if len(letters) >= 4 and s.isupper() and not s.endswith("."):
        return True
    if s.endswith(":") and len(s.split()) <= 8:
        return True
    return False


def split_sections(text: str) -> list[dict[str, Any]]:
    """Split ``text`` into sections at detected headers.

    Returns dicts ``{"title", "start", "end"}`` with character offsets into ``text``.
    """
    headers: list[tuple[int, str]] = []
    pos = 0
    for line in text.split("\n"):
        if _is_header(line):
            headers.append((pos, line.strip().lstrip("#").strip().rstrip(":")))
        pos += len(line) + 1
    if not headers:
        return [{"title": "Document", "start": 0, "end": len(text)}] if text else []

    sections: list[dict[str, Any]] = []
    if headers[0][0] > 0 and text[: headers[0][0]].strip():
        sections.append({"title": "Preamble", "start": 0, "end": headers[0][0]})
    for i, (start, title) in enumerate(headers):
        end = headers[i + 1][0] if i + 1 < len(headers) else len(text)
        sections.append({"title": title, "start": start, "end": end})
    return sections


def _split_long(body: str, max_chars: int, title: str) -> list[str]:
    """Split an oversized section on paragraph, then sentence, then hard boundaries."""
    units: list[str] = []
    for para in re.split(r"\n\s*\n", body):
        if len(para) <= max_chars:
            units.append(para)
        else:
            units.extend(s for s in re.split(r"(?<=[.!?])\s+", para) if s)
    pieces: list[str] = []
    current = ""
    for unit in units:
        while len(unit) > max_chars:  # hard cut as a last resort
            if current:
                pieces.append(current)
                current = ""
            pieces.append(unit[:max_chars])
            unit = unit[max_chars:]
        if current and len(current) + len(unit) + 2 > max_chars:
            pieces.append(current)
            current = ""
        current = f"{current}\n\n{unit}" if current else unit
    if current:
        pieces.append(current)
    return [p if i == 0 else f"[{title} (continued)]\n{p}" for i, p in enumerate(pieces)]


def chunk_sections(text: str, sections: list[dict[str, Any]], max_chars: int = 12000) -> list[str]:
    """Group sections into chunks of at most ~``max_chars``, never splitting
    mid-section unless a single section is larger than the budget."""
    chunks: list[str] = []
    current = ""
    for sec in sections:
        body = text[sec["start"] : sec["end"]].strip()
        if not body:
            continue
        if len(body) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_long(body, max_chars, sec["title"]))
            continue
        if current and len(current) + len(body) + 2 > max_chars:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{body}" if current else body
    if current:
        chunks.append(current)
    return chunks or ([text] if text else [])


# --------------------------------------------------------------------------- #
# DOM signal model
# --------------------------------------------------------------------------- #


@dataclass
class DomSignals:
    """Deterministic dark-pattern signals found in an HTML document."""

    is_html: bool = False
    form_count: int = 0
    prechecked_checkboxes: list[dict[str, Any]] = field(default_factory=list)
    prechecked_radios: list[dict[str, Any]] = field(default_factory=list)
    hidden_inputs: list[dict[str, Any]] = field(default_factory=list)
    hidden_text: list[dict[str, Any]] = field(default_factory=list)
    tiny_text: list[dict[str, Any]] = field(default_factory=list)
    low_contrast_text: list[dict[str, Any]] = field(default_factory=list)
    buttons: list[dict[str, Any]] = field(default_factory=list)
    confirmshaming_candidates: list[dict[str, Any]] = field(default_factory=list)
    price_mentions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Plain-dict form (checkpoint friendly)."""
        return asdict(self)

    def flag_count(self) -> int:
        """Number of suspicious signals (excludes neutral context like buttons/prices)."""
        return (
            len(self.prechecked_checkboxes)
            + len(self.prechecked_radios)
            + len([h for h in self.hidden_inputs if h.get("suspicious")])
            + len(self.hidden_text)
            + len(self.tiny_text)
            + len(self.low_contrast_text)
            + len(self.confirmshaming_candidates)
        )


def empty_signals() -> DomSignals:
    """Signals object for non-HTML input."""
    return DomSignals(is_html=False)


# --------------------------------------------------------------------------- #
# CSS helpers
# --------------------------------------------------------------------------- #

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255), "black": (0, 0, 0), "gray": (128, 128, 128),
    "grey": (128, 128, 128), "lightgray": (211, 211, 211), "lightgrey": (211, 211, 211),
    "silver": (192, 192, 192), "darkgray": (169, 169, 169), "darkgrey": (169, 169, 169),
    "gainsboro": (220, 220, 220), "whitesmoke": (245, 245, 245), "ivory": (255, 255, 240),
    "beige": (245, 245, 220), "red": (255, 0, 0), "blue": (0, 0, 255), "navy": (0, 0, 128),
    "yellow": (255, 255, 0), "lightyellow": (255, 255, 224), "transparent": (255, 255, 255),
}
_BLOCK_TAGS = [
    "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table",
    "form", "section", "header", "footer", "article", "fieldset", "legend", "label",
    "button", "blockquote", "nav", "main", "aside", "dt", "dd",
]
_SUSPICIOUS_FIELD_RE = re.compile(
    r"(add[-_ ]?on|upsell|upgrade|insur|protect|renew|auto|bundle|donat|tip|warrant|"
    r"premium|extend|trial|recurr|subscri|partner|share|consent|marketing)",
    re.IGNORECASE,
)
_CONFIRMSHAME_RES = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bno,?\s*thanks?,?\s*i\s*(?:don'?t|do not|prefer|hate|like|would rather|'?ll)\b",
        r"\bno,?\s*i\s*(?:don'?t|do not|hate|enjoy|like|prefer|want to)\b",
        r"\bi\s*(?:don'?t|do not)\s*(?:want|like|need|care)\b",
        r"\bi\s*(?:prefer|would rather|'?d rather)\s*(?:to\s*)?(?:pay|lose|miss|stay|be|waste)\b",
        r"\bi'?ll\s*(?:stay|remain|pass on)\s*(?:unprotected|uninformed|broke)\b",
        r"\b(?:miss out|lose out|give up)\b.{0,40}\b(?:saving|savings|deal|discount|benefit|offer)",
        r"\bi\s*(?:hate|don'?t like)\s*(?:saving|discounts?|deals?)\b",
    )
]
_PRICE_RE = re.compile(r"[$€£]\s?\d+(?:[.,]\d{2})?(?:\s*(?:/|per)\s*(?:mo(?:nth)?|yr|year|week|day))?", re.I)
_TINY_PX = 11.0
_LOW_CONTRAST = 3.0
_MIN_TEXT_LEN = 15


def _parse_declarations(block: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for decl in block.split(";"):
        if ":" in decl:
            key, val = decl.split(":", 1)
            out[key.strip().lower()] = val.strip().lower()
    return out


def _collect_css_rules(soup: BeautifulSoup) -> list[tuple[str, dict[str, str]]]:
    rules: list[tuple[str, dict[str, str]]] = []
    for style in soup.find_all("style"):
        css = re.sub(r"/\*.*?\*/", "", style.get_text() or "", flags=re.DOTALL)
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            decls = _parse_declarations(body)
            for sel in selectors.split(","):
                rules.append((sel.strip().lower(), decls))
    return rules


_SIMPLE_SEL_RE = re.compile(r"^([a-z0-9]*)((?:\.[\w-]+)*)(#[\w-]+)?$")


def _selector_matches(selector: str, el: Tag) -> bool:
    m = _SIMPLE_SEL_RE.match(selector)
    if not m or not selector:
        return False
    tag, classes, el_id = m.group(1), m.group(2), m.group(3)
    if tag and el.name != tag:
        return False
    el_classes = [c.lower() for c in (el.get("class") or [])]
    for cls in [c for c in classes.split(".") if c]:
        if cls not in el_classes:
            return False
    if el_id and (el.get("id") or "").lower() != el_id[1:]:
        return False
    return True


class _StyleResolver:
    """Resolves effective (inline + simple stylesheet) styles for elements."""

    def __init__(self, soup: BeautifulSoup) -> None:
        self.rules = _collect_css_rules(soup)
        self._cache: dict[int, dict[str, str]] = {}

    def own(self, el: Tag) -> dict[str, str]:
        key = id(el)
        if key in self._cache:
            return self._cache[key]
        merged: dict[str, str] = {}
        for selector, decls in self.rules:
            if _selector_matches(selector, el):
                merged.update(decls)
        merged.update(_parse_declarations(el.get("style", "") or ""))
        self._cache[key] = merged
        return merged

    def chain(self, el: Tag) -> list[dict[str, str]]:
        """Styles from the element up to the root (nearest first)."""
        out = [self.own(el)]
        for parent in el.parents:
            if isinstance(parent, Tag) and parent.name not in ("[document]",):
                out.append(self.own(parent))
        return out

    def inherited(self, el: Tag, prop: str) -> Optional[str]:
        for style in self.chain(el):
            if prop in style:
                return style[prop]
        return None

    def background(self, el: Tag) -> Optional[str]:
        for style in self.chain(el):
            for prop in ("background-color", "background"):
                if prop in style:
                    return style[prop]
        return None


def _to_px(value: str) -> Optional[float]:
    value = value.strip().lower()
    keywords = {"xx-small": 9.0, "x-small": 10.0}
    if value in keywords:
        return keywords[value]
    m = re.match(r"^([\d.]+)\s*(px|pt|em|rem|%)?$", value)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "px"
    return {"px": num, "pt": num * 1.333, "em": num * 16, "rem": num * 16, "%": num * 0.16}[unit]


def _parse_color(value: Optional[str]) -> Optional[tuple[int, int, int]]:
    if not value:
        return None
    value = value.strip().lower()
    # `background: #fff url(...)` etc. -> first colour-looking token
    for token in re.findall(r"#[0-9a-f]{3,6}\b|rgba?\([^)]*\)|[a-z]+", value):
        if token.startswith("#"):
            h = token[1:]
            if len(h) == 3:
                h = "".join(c * 2 for c in h)
            if len(h) == 6:
                return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        elif token.startswith("rgb"):
            nums = re.findall(r"[\d.]+", token)
            if len(nums) >= 3:
                return tuple(int(float(n)) for n in nums[:3])  # type: ignore[return-value]
        elif token in _NAMED_COLORS:
            return _NAMED_COLORS[token]
    return None


def _luminance(rgb: tuple[int, int, int]) -> float:
    def chan(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (chan(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    """WCAG 2.x contrast ratio between two RGB colours (1.0 - 21.0)."""
    l1, l2 = _luminance(fg), _luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _is_hidden_style(style: dict[str, str], el: Tag) -> Optional[str]:
    """Return a reason string if this element's OWN style/attrs hide it."""
    if el.has_attr("hidden"):
        return "hidden attribute"
    if style.get("display") == "none":
        return "display:none"
    if style.get("visibility") == "hidden":
        return "visibility:hidden"
    if style.get("opacity") in ("0", "0.0"):
        return "opacity:0"
    px = _to_px(style["font-size"]) if "font-size" in style else None
    if px is not None and px == 0:
        return "font-size:0"
    for prop in ("left", "top", "text-indent"):
        m = re.match(r"^-\s*(\d+)", style.get(prop, ""))
        if m and int(m.group(1)) >= 999:
            return f"off-screen ({prop}:{style[prop]})"
    return None


def _direct_text(el: Tag) -> str:
    return " ".join(
        s.strip() for s in el.find_all(string=True, recursive=False) if isinstance(s, NavigableString) and s.strip()
    )


def _clip(text: str, n: int = 240) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _label_for(el: Tag, soup: BeautifulSoup) -> str:
    el_id = el.get("id")
    if el_id:
        lab = soup.find("label", attrs={"for": el_id})
        if lab:
            return _clip(lab.get_text(" "), 160)
    parent_label = el.find_parent("label")
    if parent_label:
        return _clip(parent_label.get_text(" "), 160)
    sib = el.next_sibling
    while sib is not None:
        if isinstance(sib, NavigableString) and sib.strip():
            return _clip(str(sib), 160)
        if isinstance(sib, Tag):
            return _clip(sib.get_text(" "), 160)
        sib = sib.next_sibling
    return ""


# --------------------------------------------------------------------------- #
# Signal extraction
# --------------------------------------------------------------------------- #


def extract_dom_signals(soup: BeautifulSoup) -> DomSignals:
    """Scan a parsed document for deterministic dark-pattern signals."""
    sig = DomSignals(is_html=True)
    styles = _StyleResolver(soup)
    sig.form_count = len(soup.find_all("form"))

    # Pre-checked checkboxes / radios (and whether they sit inside a hidden block)
    for inp in soup.find_all("input"):
        itype = (inp.get("type") or "text").lower()
        if itype in ("checkbox", "radio") and inp.has_attr("checked"):
            hidden_parent = any(
                _is_hidden_style(styles.own(p), p) for p in [inp, *inp.parents] if isinstance(p, Tag) and p.name != "[document]"
            )
            entry = {
                "name": inp.get("name") or "",
                "id": inp.get("id") or "",
                "value": inp.get("value") or "",
                "label": _label_for(inp, soup),
                "inside_hidden_element": bool(hidden_parent),
            }
            (sig.prechecked_checkboxes if itype == "checkbox" else sig.prechecked_radios).append(entry)
        elif itype == "hidden":
            name, value = inp.get("name") or "", inp.get("value") or ""
            sig.hidden_inputs.append(
                {"name": name, "value": value, "suspicious": bool(_SUSPICIOUS_FIELD_RE.search(f"{name} {value}"))}
            )

    # Hidden / tiny / low-contrast text
    for el in soup.find_all(True):
        if el.name in ("script", "style", "head", "title", "meta", "link", "noscript", "option"):
            continue
        text = _direct_text(el)
        if not text and not el.find(string=True):
            continue
        reason = _is_hidden_style(styles.own(el), el)
        if reason and not any(
            _is_hidden_style(styles.own(p), p) for p in el.parents if isinstance(p, Tag) and p.name != "[document]"
        ):
            full = _clip(el.get_text(" "), 300)
            if full:
                sig.hidden_text.append({"reason": reason, "text": full, "tag": el.name})
            continue
        if len(text) < _MIN_TEXT_LEN:
            continue

        size = styles.inherited(el, "font-size")
        px = _to_px(size) if size else None
        if px is not None and 0 < px <= _TINY_PX:
            sig.tiny_text.append({"font_size": size, "text": _clip(text, 300), "tag": el.name})

        fg = _parse_color(styles.inherited(el, "color"))
        bg = _parse_color(styles.background(el)) or (255, 255, 255)
        opacity = styles.inherited(el, "opacity")
        low = None
        if fg is not None:
            ratio = contrast_ratio(fg, bg)
            if ratio < _LOW_CONTRAST:
                low = f"contrast {ratio:.2f}:1"
        if low is None and opacity:
            try:
                if 0 < float(opacity) <= 0.4:
                    low = f"opacity {opacity}"
            except ValueError:
                pass
        if low:
            sig.low_contrast_text.append({"reason": low, "text": _clip(text, 300), "tag": el.name})

    # Buttons, links, and confirmshaming candidates
    def add_button(kind: str, text: str, el: Tag) -> None:
        text = _clip(text, 160)
        if text and (kind, text) not in {(b["kind"], b["text"]) for b in sig.buttons}:
            sig.buttons.append(
                {
                    "kind": kind,
                    "text": text,
                    "font_size": styles.inherited(el, "font-size") or "",
                    "color": styles.inherited(el, "color") or "",
                }
            )

    for btn in soup.find_all("button"):
        add_button("button", btn.get_text(" "), btn)
    for inp in soup.find_all("input"):
        if (inp.get("type") or "").lower() in ("submit", "button", "image"):
            add_button("input", inp.get("value") or inp.get("alt") or "", inp)
    for a in soup.find_all("a"):
        add_button("link", a.get_text(" "), a)

    candidates = [(b["kind"], b["text"]) for b in sig.buttons]
    candidates += [("label", _clip(lab.get_text(" "), 160)) for lab in soup.find_all("label")]
    for kind, text in candidates:
        normalized = text.replace("\u2019", "'").replace("\u2018", "'")
        if any(rx.search(normalized) for rx in _CONFIRMSHAME_RES):
            sig.confirmshaming_candidates.append({"kind": kind, "text": text})

    body_text = soup.get_text(" ")
    prices: list[str] = []
    for m in _PRICE_RE.findall(body_text):
        m = re.sub(r"\s+", " ", m).strip()
        if m not in prices:
            prices.append(m)
    sig.price_mentions = prices[:12]
    return sig


def parse_html(html: str) -> tuple[str, DomSignals]:
    """Parse HTML into ``(clean_text, DomSignals)``.

    ``clean_text`` keeps *all* text found in the DOM (including hidden/tiny
    blocks, which are separately flagged in the signals) so any quote an LLM
    cites can be verified against it. Checkbox state and button labels are
    rendered inline as ``[x]`` / ``[ ]`` / ``[BUTTON: ...]`` markers.
    """
    soup = BeautifulSoup(html, "html.parser")
    signals = extract_dom_signals(soup)

    for tag in soup(["script", "style", "noscript", "template", "head"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for inp in soup.find_all("input"):
        itype = (inp.get("type") or "text").lower()
        if itype in ("checkbox", "radio"):
            inp.replace_with("[x] " if inp.has_attr("checked") else "[ ] ")
        elif itype in ("submit", "button", "image"):
            inp.replace_with(f"[BUTTON: {inp.get('value') or inp.get('alt') or ''}] ")
        else:
            inp.decompose()
    for el in soup.find_all(_BLOCK_TAGS):
        el.insert_before("\n")
        el.insert_after("\n")
    return normalize_text(soup.get_text("")), signals


def summarize_signals(signals: dict[str, Any]) -> str:
    """Render DOM signals as compact bullet text for LLM prompts."""
    if not signals or not signals.get("is_html"):
        return "Input is plain text: no DOM signals available."
    lines: list[str] = []

    def add(title: str, items: list[str]) -> None:
        if items:
            lines.append(f"- {title}:")
            lines.extend(f"    * {i}" for i in items[:8])

    add("PRE-CHECKED CHECKBOXES", [
        f"name={c['name']!r} label={c['label']!r}" + (" (inside hidden element)" if c.get("inside_hidden_element") else "")
        for c in signals.get("prechecked_checkboxes", [])
    ])
    add("PRE-SELECTED RADIOS", [f"name={c['name']!r} label={c['label']!r}" for c in signals.get("prechecked_radios", [])])
    add("HIDDEN FORM INPUTS", [
        f"{h['name']}={h['value']!r}" + (" [suspicious name]" if h.get("suspicious") else "")
        for h in signals.get("hidden_inputs", [])
    ])
    add("HIDDEN TEXT BLOCKS", [f"[{h['reason']}] {h['text']!r}" for h in signals.get("hidden_text", [])])
    add("TINY-FONT TEXT", [f"[{t['font_size']}] {t['text']!r}" for t in signals.get("tiny_text", [])])
    add("LOW-CONTRAST TEXT", [f"[{t['reason']}] {t['text']!r}" for t in signals.get("low_contrast_text", [])])
    add("BUTTONS/LINKS", [f"{b['kind']}: {b['text']!r}" for b in signals.get("buttons", [])])
    add("CONFIRMSHAMING CANDIDATES", [f"{c['kind']}: {c['text']!r}" for c in signals.get("confirmshaming_candidates", [])])
    if signals.get("price_mentions"):
        lines.append("- PRICES MENTIONED: " + ", ".join(signals["price_mentions"]))
    return "\n".join(lines) if lines else "HTML input: no suspicious DOM signals detected."


