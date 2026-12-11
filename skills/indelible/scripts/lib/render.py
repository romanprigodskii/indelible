"""Sheet rendering: one visible sheet spec -> LaTeX, HTML, typst or Markdown, and the PDF backends.

The renderer chain (CONTRACT section 7.4) is::

    LaTeX (tectonic, xelatex or lualatex)  ->  typst  ->
    Chrome/Chromium/Edge headless printing the HTML to PDF  ->  HTML  ->  Markdown

``sheet build`` uses the backend recorded by ``doctor`` first, then tries the
chain in order. A backend that fails moves on to the next one automatically.

Everything here reads only the *visible* spec. The answer key is never passed
to this module, so nothing it writes can contain an answer.

Public API::

    detect_backends(quick=False) -> [{"name","found","ok","detail","path"}, ...]
        one row per backend checked, in chain order (the LaTeX engines, typst,
        chrome, html, md). ``ok`` is the result of a real test compile of the
        shipped template (``quick`` only checks that the program exists).
    working_backends(quick=False) -> ["latex", "typst", "chrome", "html", "md"] (the ok ones)
    latex_setup(platform=None) -> {"engine", "install", "how", "warmup"}: what doctor offers
        when no LaTeX engine works (an install command, never run by the scripts)
    render_latex(spec, **ctx) / render_html(spec, **ctx) / render_typst(spec, **ctx)
        / render_markdown(spec, **ctx) -> str
    render_sheet(spec, out_dir, base, fmt=None, preferred=None, **ctx)
        -> {"backend", "files": [primary, source?], "notes": [...]}
    visible_texts(spec) -> [str]   every learner-visible string the spec produces (lint L8)
    provenance(spec) -> "Practice — written by Claude" | "Measurement — ..."

``ctx`` keywords: ``date`` (the sitting date; default today; ``False`` prints
a blank date line to fill in, for a sheet built ahead with no block), ``tools``
(default ``spec.tools`` or "none"), ``lang`` (an ISO 639 code for
hyphenation), ``profile`` (the subject profile: ``code`` sheets get the code
wording in the rules box), ``reference_sheet`` (the exam gives a formula sheet:
closed-book sheets allow a clean copy of it), ``sheet_code`` (the sheet code from the
sheet row, e.g. "IELTS-07": printed in the header, so a photo or a notebook page
can be matched to its sheet), ``answer_form`` (the subject's ``format.answer_form``:
"typed" asks for the answers typed and sent in one message when the learner stops,
and failure gates ask for those answers, not a photo).

Code: item text and theory bodies may hold fenced code blocks (lines between
```` ``` ```` fences) and inline `code spans`. They are printed verbatim in a
monospace font with their indentation: ``<pre><code>`` in HTML, fenced
blocks and spans in Markdown, raw blocks in typst.

Maths: any visible text may hold LaTeX maths, ``$...$`` inline and ``$$...$$``
displayed, on one line (never inside code). An opening ``$`` is followed by a
non-space and a closing one follows a non-space and is not followed by a
digit, so "$5 and $10" stays text; ``\\$`` is a literal dollar. The LaTeX
backend typesets it; HTML and typst print a Unicode reading of it
(``math_text``: ``\\frac{1}{3x^{3}}`` -> ``1/(3x³)``); Markdown keeps the
``$...$`` source. ``math_problem`` refuses commands that read or write files,
redefine anything or reach the engine (lint L15); the renderer prints such
maths as text. In a theory section, a paragraph of displayed maths only is
set in a shaded box.

Tables: a paragraph whose every line starts and ends with ``|`` is a table;
a ``|---|---|`` second line makes the first line its header. Cells may hold
maths and code spans; ``\\|`` is a literal bar.

An item's optional ``scaffold`` prints working lines (a list of labels, each
with a line to write on) or an empty table (``{"columns": [...], "rows": N}``)
between its text and its first box: a place for each step the learner is to
write, never a question, so it is not counted, keyed or graded.

Answer boxes are sized from the question's ``answer_form`` (``letter``,
``number``, ``word`` and ``test-line`` get a one-line box; ``none`` gets no
box, e.g. a code task answered in the editor), or its label ("letter",
"number", "one word", "TRUE / FALSE / NOT GIVEN"), else from the layer.

LaTeX engines run with no shell escape and, for tectonic, only its local
package cache (``-C``), so a build never downloads anything. Fetching the
packages once is the learner's step, offered by doctor (``latex_setup``).

Python 3.9+, standard library only.
"""

import html as _html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from string import Template

from lib import TEMPLATES_DIR, dates, schema
from lib import io as fio

BACKENDS = ("latex", "typst", "chrome", "html", "md")
PDF_BACKENDS = ("latex", "typst", "chrome")
LATEX_ENGINES = ("tectonic", "xelatex", "lualatex")
FORMATS = ("pdf", "html", "md")
RENDER_TIMEOUT_S = 60
# tectonic's first build of a sheet may fetch nothing (-C) but still lays out its format file.
LATEX_TIMEOUT_S = 120
LATEX_NOT_CACHED = "its LaTeX packages are not downloaded yet"
# What tectonic says when a file it needs isn't in its cache (it never downloads under -C).
TECTONIC_MISSING = ("failed to open input file", "not in the cache", "only-cached", "not loadable",
                    "could not locate a virtual/physical font", "unable to generate pk font", "not found")

# Chrome/Chromium/Edge flags that keep a headless print off the network. A fresh
# profile otherwise starts the browser's own background traffic at once (component
# and safe-browsing updates, variations, DNS-over-HTTPS). The page printed is a local
# file with nothing to fetch, so every connection is refused: all traffic goes to a
# proxy that isn't there, and no host name resolves. The copy in cmd_setup.py
# (doctor's fallback test print) must stay the same; tests check both.
BROWSER_OFFLINE_FLAGS = (
    "--disable-background-networking", "--disable-component-update", "--disable-sync",
    "--disable-default-apps", "--no-pings", "--metrics-recording-only",
    "--proxy-server=127.0.0.1:9", "--host-resolver-rules=MAP * ~NOTFOUND",
)

READ_THEN_CLOSE = ("theory", "external", "example")
IN_VIEW_TYPES = READ_THEN_CLOSE + ("repair",)   # read with the page open; every other type is closed book
THEORY_BEARING = ("theory", "external", "example", "repair")
BLANK_DATE = "Date: ____________"
NO_LEAST_SURE = ("theory", "external", "example", "triage")

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]

# A word the learner was never given is Claude's mistake (session-grade.md §5). A word defined on an
# earlier sheet (defined_on:<id>, the drills' usual case) is not, so the rule says "never explained
# to you", not "not on this sheet"; and it asks for the word itself, which marking looks up.
V_RULE = ("If a word here was never explained to you, on this sheet or an earlier one, write it beside "
          "that answer: that's my mistake, not yours.")
# The sheets the hint ladder serves (session-teach.md §3): the learner is told they may ask, since
# the ladder starts only when they speak up. Mixed, review and measuring sheets get no hints.
HINT_TYPES = ("theory", "external", "example", "repair", "drills")
STUCK_LINE = "Stuck on a question after a real try? Tell me its number: you get a small hint, never the answer."
# A mock, or a sheet of official questions only, is sat as the exam sets it: the exam has no
# check column, so its rules box says to check as in the exam (lint L2 asks for no check line).
EXAM_CHECK_LINE = "Check your answers as you would in the exam: there is no check line on this sheet."
# The pencils are printed last and marked with the sheet still open (session-teach.md §2: marking
# points back to a step of the worked case), so the sheet is put away only after that, and "closed"
# is the learner's signal for the drills.
CLOSE_LINE_THEORY = ("Send me your pencil answers and keep this sheet open until I've marked them. "
                     "Then put it away and tell me “closed”. The drills come on their own sheet.")
CLOSE_LINE_EXAMPLE = "Close this sheet now, then go back to your question."
START_LABEL = "Start time:"
STOP_LABEL = "Stop time:"
# The closing line asks about the idea the learner chose, not a possible slip: doubt tends to fire on
# arithmetic, while the costly misses are confident misreadings (method.md §4). One wording for every subject.
LEAST_SURE_LABEL = "Least sure I chose the right idea (item numbers):"
# Joined to the time line, not a line of its own (the rules box stays at 8 lines at most): a line left
# blank reads the same as "none", so the learner is told that "none" is an answer.
LEAST_SURE_RULE = "Then fill in the Least-sure line: item numbers, or “none”."
CHECK_LABEL = "Check:"
# Printed under a prequestion's questions: a guess before reading gives the reading a target, and
# helps even when it is wrong, once the answer follows (method.md R53). Nobody marks it.
GUESS_LINE = ("Write a guess on paper before reading on. Wrong guesses are expected and help. "
              "The answer is further down this sheet.")
# A theory section's heading when the spec gives none. "What it is and why" is the meaning box: what the
# object is, and why the rule follows from it, between the worked case and the rule (lint L13).
SECTION_TITLES = {"prequestion": "Before you read: have a guess", "worked": "Worked case",
                  "meaning": "What it is and why", "rule": "The rule",
                  "contrast": "Contrast", "both_hold": "When both hold", "warning": "Warning",
                  "where": "Where this lives"}

# Answer-box heights (mm) by layer; generous, for handwriting.
BOX_MM = {"procedural": 32, "conceptual": 30, "verbal": 18, "reading": 16, "production": 80, "code": 50}
BOX_MM_DEFAULT = 24
# ... but the answer's form wins: a letter or a number needs one line, not half a page.
FORM_MM = {"letter": 12, "choice": 12, "number": 14, "numeral": 12, "word": 14, "one-word": 14,
           "test-line": 14, "short": 18, "sentence": 24, "long": 80, "essay": 80, "extended": 80,
           "code": 50, "none": 0}
SMALL_BOX_MM = 14
SMALL_LABEL_RE = re.compile(r"\b(letter|number|numeral|one word|roman numeral|true|false|not given)\b", re.I)
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*([A-Za-z0-9_+.#-]*)[ \t]*$")
CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
KEEP_MAX_CHARS = 700  # items with a stem up to this long stay on one page with their questions


# ==========================================================================
# Small helpers
# ==========================================================================

def _s(value):
    """Any value -> a clean one-line-or-more string ('' for None)."""
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _num(x):
    """12.0 -> '12'; 7.5 -> '7.5'."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return _s(x)
    if f == int(f):
        return str(int(f))
    return ("%.1f" % f).rstrip("0").rstrip(".")


def _minutes_int(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    i = int(f)
    return i if f == i else i + 1


def paragraphs(text):
    """Text -> paragraphs (split on blank lines), each a list of lines."""
    text = _s(text).strip("\n")
    if not text.strip():
        return []
    out = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = [ln.rstrip() for ln in block.split("\n")]
        lines = [ln for ln in lines if ln.strip()]
        if lines:
            out.append(lines)
    return out


def date_line(d):
    """date -> 'Thursday 15 October 2026' (locale-independent)."""
    d = dates.to_date(d)
    return "%s %d %s %d" % (dates.WEEKDAY_NAMES[d.weekday()], d.day, MONTHS[d.month - 1], d.year)


def segments(text):
    """Text -> blocks: ``{"kind": "p", "lines": [...]}`` paragraphs (split on blank
    lines), ``{"kind": "code", "lang": str, "text": str}`` fenced code blocks,
    whose lines keep their indentation and blank lines, and
    ``{"kind": "table", "header": bool, "rows": [[cell, ...], ...]}`` tables
    (a paragraph of ``| a | b |`` lines; module docstring)."""
    out, para, code, fence, lang = [], [], [], None, ""

    def flush():
        if para:
            out.append(_table_block(para) or {"kind": "p", "lines": list(para)})
            del para[:]

    for raw in _s(text).split("\n"):
        if fence is None:
            m = FENCE_RE.match(raw)
            if m:
                flush()
                fence, lang, code = m.group(1), m.group(2), []
                continue
            if not raw.strip():
                flush()
                continue
            para.append(raw.rstrip())
        else:
            stripped = raw.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                out.append({"kind": "code", "lang": lang, "text": "\n".join(code)})
                fence = None
                continue
            code.append(raw.rstrip().expandtabs(4))
    if fence is not None:
        out.append({"kind": "code", "lang": lang, "text": "\n".join(code)})
    flush()
    return out


def split_code_spans(line):
    """A line -> [(is_code, text)] around inline `code spans` (the backticks dropped)."""
    parts, pos = [], 0
    for m in CODE_SPAN_RE.finditer(line):
        if m.start() > pos:
            parts.append((False, line[pos:m.start()]))
        body = m.group(2)
        if len(m.group(1)) > 1 and body.startswith(" ") and body.endswith(" ") and body.strip():
            body = body[1:-1]
        parts.append((True, body))
        pos = m.end()
    if pos < len(line):
        parts.append((False, line[pos:]))
    return parts or [(False, "")]


# ==========================================================================
# Maths: $...$ and $$...$$ (see the module docstring)
# ==========================================================================

def math_ranges(text):
    """``[(start, end, kind, source)]`` for each maths span in one line of text (no code
    spans in it): kind ``math`` for ``$...$``, ``display`` for ``$$...$$``."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "$":
            if text.startswith("$$", i):
                j = i + 2
                while j < n and not text.startswith("$$", j):
                    j += 2 if text[j] == "\\" else 1
                if j < n and text[i + 2:j].strip():
                    out.append((i, j + 2, "display", text[i + 2:j].strip()))
                    i = j + 2
                    continue
                i += 2
                continue
            if i + 1 < n and not text[i + 1].isspace():
                k = i + 1
                while k < n and text[k] != "$":
                    k += 2 if text[k] == "\\" else 1
                if (k < n and k > i + 1 and not text[k - 1].isspace() and not text.startswith("$$", k)
                        and not (k + 1 < n and text[k + 1].isdigit())):
                    out.append((i, k + 1, "math", text[i + 1:k]))
                    i = k + 1
                    continue
        i += 1
    return out


def split_math(text):
    """One line of text (no code spans) -> ``[(kind, text)]``, kind ``text``, ``math`` or
    ``display``. ``\\$`` in the text parts becomes ``$``."""
    parts, pos = [], 0
    for start, end, kind, src in math_ranges(text):
        if start > pos:
            parts.append(("text", text[pos:start].replace("\\$", "$")))
        parts.append((kind, src))
        pos = end
    if pos < len(text):
        parts.append(("text", text[pos:].replace("\\$", "$")))
    return parts or [("text", "")]


def inline_parts(line):
    """A line -> ``[(kind, text)]``: ``code`` spans first, then maths in what is left."""
    out = []
    for is_code, t in split_code_spans(line):
        if is_code:
            out.append(("code", t))
        else:
            out.extend(p for p in split_math(t) if p != ("text", ""))
    return out or [("text", "")]


def has_math(text):
    """True when the text (outside code) holds a $...$ or $$...$$ span."""
    for blk in segments(text):
        if blk["kind"] == "code":
            continue
        lines = blk["lines"] if blk["kind"] == "p" else [c for row in blk["rows"] for c in row]
        if any(k in ("math", "display") for ln in lines for k, _ in inline_parts(ln)):
            return True
    return False


# Environments maths may use, and commands it may not: anything that reads or writes a file,
# defines or redefines, changes category codes or reaches the engine. Text outside maths is
# always escaped, so these lists only guard the inside of $...$.
MATH_ENVS = ("matrix", "pmatrix", "bmatrix", "Bmatrix", "vmatrix", "Vmatrix", "smallmatrix", "cases",
             "aligned", "gathered", "array", "split")
MATH_BANNED = frozenset("""
    input include InputIfFileExists includegraphics includepdf write immediate openout openin closeout closein
    read readline catcode lccode uccode mathcode delcode sfcode def edef gdef xdef let futurelet glet
    newcommand renewcommand providecommand DeclareRobustCommand DeclareMathOperator newenvironment
    renewenvironment newcount newdimen newtoks newif csname endcsname expandafter noexpand unexpanded
    special directlua latelua luaexec luadirect usepackage RequirePackage documentclass makeatletter
    makeatother endinput verb url href scantokens everypar everymath everydisplay everyhbox everyvbox
    everyjob everyeof everycr output shipout afterassignment aftergroup uppercase lowercase loop repeat
    primitive pdfprimitive jobname errmessage message typeout show showthe showbox batchmode nonstopmode
    scrollmode errorstopmode dump pdfobj pdfliteral XeTeXinterchartoks string meaning detokenize
    """.split())
_TEX_CMD_RE = re.compile(r"\\([A-Za-z@]+)")
_TEX_ENV_RE = re.compile(r"\\(begin|end)\s*\{([^{}]*)\}")


def math_problem(src):
    """None when ``src`` (the inside of one $...$) is safe to typeset, else a short reason."""
    src = _s(src)
    if "^^" in src:
        return "TeX character codes (^^)"
    if "$" in src.replace("\\$", ""):
        return "a $ inside maths"
    depth, i = 0, 0
    while i < len(src):
        if src[i] == "\\":
            i += 2
            continue
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth < 0:
                return "a } with no {"
        i += 1
    if depth:
        return "a { with no }"
    for m in _TEX_CMD_RE.finditer(src):
        name = m.group(1)
        if "@" in name:
            return "an internal command (\\%s)" % name
        if name in MATH_BANNED:
            return "\\%s is not allowed in maths" % name
    envs = list(_TEX_ENV_RE.finditer(src))
    if len(envs) != len(re.findall(r"\\(?:begin|end)(?![A-Za-z])", src)):
        return "\\begin or \\end without {name}"
    stack = []
    for m in envs:
        env = m.group(2).strip()
        if env not in MATH_ENVS:
            return "environment %s is not allowed in maths" % env
        if m.group(1) == "begin":
            stack.append(env)
        elif not stack or stack.pop() != env:
            return "\\end{%s} does not close the last \\begin" % env
    if stack:
        return "\\begin{%s} is never closed" % stack[-1]
    return None


_SUP = dict(zip("0123456789+-−=()abcdefghijklmnoprstuvwxyz",
                "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ"))
_SUB = dict(zip("0123456789+-−=()aehijklmnoprstuvx",
                "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"))
_MATH_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ",
    "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "pi": "π", "varpi": "ϖ", "rho": "ρ", "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ",
    "upsilon": "υ", "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ",
    "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ", "Phi": "Φ",
    "Psi": "Ψ", "Omega": "Ω",
    "le": "≤", "leq": "≤", "leqslant": "≤", "ge": "≥", "geq": "≥", "geqslant": "≥", "ne": "≠", "neq": "≠",
    "approx": "≈", "sim": "∼", "simeq": "≃", "cong": "≅", "equiv": "≡", "propto": "∝", "ll": "≪", "gg": "≫",
    "pm": "±", "mp": "∓", "times": "×", "cdot": "·", "div": "÷", "ast": "∗", "star": "⋆", "circ": "∘",
    "bullet": "•", "oplus": "⊕", "otimes": "⊗",
    "to": "→", "rightarrow": "→", "longrightarrow": "→", "leftarrow": "←", "gets": "←", "Rightarrow": "⇒",
    "implies": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔", "iff": "⇔", "leftrightarrow": "↔",
    "mapsto": "↦", "uparrow": "↑", "downarrow": "↓",
    "infty": "∞", "partial": "∂", "nabla": "∇", "int": "∫", "iint": "∬", "oint": "∮", "sum": "Σ",
    "prod": "Π", "in": "∈", "notin": "∉", "ni": "∋", "subset": "⊂", "subseteq": "⊆", "supset": "⊃",
    "supseteq": "⊇", "cup": "∪", "cap": "∩", "setminus": "∖", "emptyset": "∅", "varnothing": "∅",
    "forall": "∀", "exists": "∃", "neg": "¬", "lnot": "¬", "land": "∧", "wedge": "∧", "lor": "∨",
    "vee": "∨", "top": "⊤", "bot": "⊥", "perp": "⊥", "parallel": "∥", "mid": "|", "vert": "|", "lvert": "|",
    "rvert": "|", "Vert": "‖", "lVert": "‖", "rVert": "‖", "angle": "∠", "triangle": "△", "degree": "°",
    "prime": "′", "ldots": "…", "dots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱", "checkmark": "✓",
    "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋", "lceil": "⌈", "rceil": "⌉", "hbar": "ℏ",
    "ell": "ℓ", "lbrace": "{", "rbrace": "}", "colon": ":", "lt": "<", "gt": ">", "therefore": "∴",
    "because": "∵", "aleph": "ℵ", "Re": "ℜ", "Im": "ℑ", "wp": "℘",
}
_MATH_FUNCS = frozenset("""ln log lg exp sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh coth lim
    liminf limsup max min sup inf det dim ker deg gcd lcm arg Pr hom mod""".split())
_MATH_SPACE = {",": " ", ":": " ", ";": " ", " ": " ", "!": "", "quad": "\u2003", "qquad": "\u2003\u2003",
               "enspace": " ", "thinspace": " ", "medspace": " ", "thickspace": " ", "negthinspace": ""}
_MATH_DROP = frozenset("""displaystyle textstyle scriptstyle scriptscriptstyle limits nolimits nonumber notag
    left right big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr middle strut""".split())
_MATH_TEXT = frozenset("text textrm textnormal textit textbf textsf texttt mbox hbox operatorname".split())
_MATH_STYLE = frozenset("mathrm mathit mathbf mathsf mathtt mathnormal boldsymbol bm mathcal mathscr "
                        "mathfrak boxed underbrace overbrace".split())
_MATH_ACCENT = {"bar": "\u0304", "overline": "\u0305", "hat": "\u0302", "widehat": "\u0302", "vec": "\u20d7",
                "dot": "\u0307", "ddot": "\u0308", "tilde": "\u0303", "widetilde": "\u0303", "underline": "\u0332",
                "overrightarrow": "\u20d7", "acute": "\u0301", "grave": "\u0300", "check": "\u030c",
                "breve": "\u0306"}
_MATH_BB = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ", "P": "ℙ", "E": "𝔼"}
_ENV_BRACKETS = {"pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"), "vmatrix": ("|", "|"),
                 "Vmatrix": ("‖", "‖"), "cases": ("{ ", "")}
_SIMPLE_RE = re.compile(r"\d+(?:[.,]\d+)?|[^\W\d_][\u00b2\u00b3\u00b9\u02b0-\u02ff\u0300-\u036f"
                        r"\u1d2c-\u1dbf\u2070-\u209f\u20d7′]*|\S[\u0300-\u036f\u20d7]*")


class _TexReader(object):
    def __init__(self, s):
        self.s, self.i = s, 0

    def more(self):
        return self.i < len(self.s)

    def peek(self):
        return self.s[self.i] if self.i < len(self.s) else ""

    def skip_spaces(self):
        while self.more() and self.s[self.i].isspace():
            self.i += 1

    def raw_group(self):
        """The text of a {...} group (its braces dropped), or one character."""
        self.skip_spaces()
        if self.peek() != "{":
            c = self.peek()
            self.i += 1 if c else 0
            return c
        depth, start = 0, self.i
        while self.more():
            c = self.s[self.i]
            if c == "\\":
                self.i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    self.i += 1
                    return self.s[start + 1:self.i - 1]
            self.i += 1
        return self.s[start + 1:]

    def optional(self):
        """The text of a [...] optional argument, or None."""
        self.skip_spaces()
        if self.peek() != "[":
            return None
        end = self.s.find("]", self.i)
        if end < 0:
            return None
        arg, self.i = self.s[self.i + 1:end], end + 1
        return arg


def _outer_parens(s):
    """True when s is one bracketed group, '(...)'."""
    if not (s.startswith("(") and s.endswith(")")):
        return False
    depth = 0
    for k, ch in enumerate(s):
        depth += 1 if ch == "(" else -1 if ch == ")" else 0
        if depth == 0 and k < len(s) - 1:
            return False
    return True


def _wrap(s):
    """A numerator, denominator or root of more than one symbol gets brackets (SKILL.md's rule)."""
    s = s.strip()
    return s if (_SIMPLE_RE.fullmatch(s) or _outer_parens(s)) else "(%s)" % s


def _script(arg, mark):
    table = _SUP if mark == "^" else _SUB
    plain = arg.strip()
    tight = plain.replace(" ", "")
    if tight and all(ch in table for ch in tight):
        return "".join(table[ch] for ch in tight)
    if len(plain) == 1 or _outer_parens(plain):
        return mark + plain
    return "%s(%s)" % (mark, plain)


def _mt_arg(r):
    """One argument: a {group}, a command or one character, converted."""
    r.skip_spaces()
    c = r.peek()
    if c == "{":
        r.i += 1
        return _mt_parse(r, closing=True)
    if c == "\\":
        return _mt_command(r)
    r.i += 1 if c else 0
    return {"-": "−", "'": "′"}.get(c, c)


def _mt_command(r):
    r.i += 1  # the backslash
    c = r.peek()
    if not c:
        return ""
    if not c.isalpha():
        r.i += 1
        if c == "\\":
            return "; "
        return _MATH_SPACE.get(c, {"|": "‖"}.get(c, c))
    start = r.i
    while r.more() and r.s[r.i].isalpha():
        r.i += 1
    name = r.s[start:r.i]
    if name in _MATH_SPACE:
        return _MATH_SPACE[name]
    if name in _MATH_DROP:
        r.skip_spaces()
        if name in ("left", "right", "middle") or name.startswith(("big", "Big")):
            if r.peek() == ".":
                r.i += 1
            elif r.peek() and r.peek() != "\\":
                c = r.peek()
                r.i += 1
                return c
        return ""
    if name in _MATH_SYMBOLS:
        return _MATH_SYMBOLS[name]
    if name in _MATH_FUNCS:
        return name
    if name in ("frac", "dfrac", "tfrac", "cfrac"):
        a = _mt_arg(r)
        b = _mt_arg(r)
        return "%s/%s" % (_wrap(a), _wrap(b))
    if name in ("binom", "dbinom", "tbinom"):
        a = _mt_arg(r)
        b = _mt_arg(r)
        return "C(%s, %s)" % (a.strip(), b.strip())
    if name == "sqrt":
        idx = r.optional()
        body = _wrap(_mt_arg(r))
        idx = _mt_parse(_TexReader(idx)).strip() if idx is not None else ""
        if idx in ("", "2"):
            return "√" + body
        return {"3": "∛", "4": "∜"}.get(idx, _script(idx, "^") + "√") + body
    if name in _MATH_TEXT:
        return re.sub(r"\\(.)", r"\1", r.raw_group())
    if name in _MATH_STYLE:
        return _mt_arg(r)
    if name == "mathbb":
        g = r.raw_group().strip()
        return "".join(_MATH_BB.get(ch, ch) for ch in g)
    if name in _MATH_ACCENT:
        body, mark = _mt_arg(r).strip(), _MATH_ACCENT[name]
        if name in ("overline", "underline") and len(body) > 1:
            return "".join(ch + mark for ch in body)
        return body + mark
    if name == "not":
        nxt = _mt_arg(r)
        return {"=": "≠", "∈": "∉", "⊂": "⊄", "≡": "≢"}.get(nxt, nxt + "\u0338")
    if name in ("pmod", "bmod"):
        if name == "pmod":
            return " (mod %s)" % _mt_arg(r).strip()
        return " mod "
    if name in ("color", "phantom", "hphantom", "vphantom", "label", "tag", "hspace", "vspace"):
        r.raw_group()
        return " " if name == "hspace" else ""
    if name == "textcolor":
        r.raw_group()
        return _mt_arg(r)
    if name in ("begin", "end"):
        env = r.raw_group().strip()
        if name == "begin" and env == "array":
            r.raw_group()   # the column spec
        pair = _ENV_BRACKETS.get(env, ("", ""))
        return pair[0] if name == "begin" else pair[1]
    return name


def _mt_parse(r, closing=False):
    out = []
    while r.more():
        c = r.s[r.i]
        if c == "}":
            r.i += 1
            if closing:
                break
            continue
        if c == "{":
            r.i += 1
            out.append(_mt_parse(r, closing=True))
        elif c in "^_":
            r.i += 1
            out.append(_script(_mt_arg(r), c))
        elif c == "\\":
            out.append(_mt_command(r))
        elif c.isspace():
            r.i += 1
            if out and not out[-1].endswith(" "):
                out.append(" ")
        else:
            r.i += 1
            out.append({"-": "−", "'": "′", "~": " ", "&": "  "}.get(c, c))
    return "".join(out)


def math_text(src):
    """A Unicode reading of LaTeX maths, for the backends that can't typeset it:
    ``\\int \\frac{1}{x^{4}}\\,dx`` -> ``∫ 1/x⁴ dx``."""
    out = re.sub(r" {2,}", " ", _mt_parse(_TexReader(_s(src))))
    out = re.sub(r"([(\[{]) ", r"\1", out)
    return re.sub(r" ([)\]};])", r"\1", out).strip()


def plain_text(text):
    """Text with each maths span replaced by its Unicode reading; code (spans and fenced
    blocks) left as it is. The checks that read visible words (lint) read this."""
    out, fence = [], None
    for raw in _s(text).split("\n"):
        if fence is None:
            m = FENCE_RE.match(raw)
            if m:
                fence = m.group(1)
                out.append(raw)
                continue
        else:
            stripped = raw.strip()
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
            out.append(raw)
            continue
        pieces, pos = [], 0
        for m in CODE_SPAN_RE.finditer(raw):
            pieces.append(_plain_math(raw[pos:m.start()]))
            pieces.append(m.group(0))
            pos = m.end()
        pieces.append(_plain_math(raw[pos:]))
        out.append("".join(pieces))
    return "\n".join(out)


def _plain_math(text):
    return "".join(math_text(t) if k in ("math", "display") else t for k, t in split_math(text))


# ==========================================================================
# Tables
# ==========================================================================

TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")
TABLE_RULE_RE = re.compile(r"^\s*\|(\s*:?-{3,}:?\s*\|)+\s*$")


def table_cells(line):
    """``| a | $|x|$ | b \\| c |`` -> ``["a", "$|x|$", "b | c"]``: bars inside maths or code
    spans, or escaped, are not cell breaks."""
    s = line.strip()[1:-1]
    shield = [(m.start(), m.end()) for m in CODE_SPAN_RE.finditer(s)]
    rest = s
    for a, b in shield:
        rest = rest[:a] + " " * (b - a) + rest[b:]
    shield += [(a, b) for a, b, _, _ in math_ranges(rest)]
    cells, cur, i = [], [], 0
    while i < len(s):
        if any(a <= i < b for a, b in shield):
            cur.append(s[i])
            i += 1
            continue
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if s[i] == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(s[i])
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _table_block(lines):
    """Paragraph lines -> a table block, or None when they aren't a table."""
    if not lines or not all(TABLE_LINE_RE.match(ln) for ln in lines):
        return None
    header = len(lines) >= 2 and bool(TABLE_RULE_RE.match(lines[1]))
    rows = [table_cells(ln) for k, ln in enumerate(lines) if not (header and k == 1)]
    n = max(len(r) for r in rows)
    rows = [r + [""] * (n - len(r)) for r in rows]
    return {"kind": "table", "header": header, "rows": rows}


def _items(spec):
    return [it for it in (spec.get("items") or []) if isinstance(it, dict)]


def _asks(item):
    return [a for a in (item.get("asks") or []) if isinstance(a, dict)]


def ask_count(spec):
    return sum(len(_asks(it)) for it in _items(spec))


def provenance(spec):
    """The header's provenance line."""
    t = spec.get("type")
    if t in schema.MEASURING_TYPES:
        items = _items(spec)
        if items and all(_s(it.get("origin")).startswith("official:") for it in items):
            return "Measurement — official"
        return "Measurement — written by Claude"
    return "Practice — written by Claude"


def _range_text(nums):
    """[1, 2, 3] -> '1–3'; [1, 3, 5] -> '1, 3 and 5'."""
    nums = [n for n in nums]
    try:
        ints = [int(n) for n in nums]
        if ints == list(range(ints[0], ints[0] + len(ints))):
            return "%d–%d" % (ints[0], ints[-1])
    except (TypeError, ValueError):
        pass
    parts = [_s(n) for n in nums]
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def gate_text(three, typed=False):
    """The failure gate over three items. Any mix counts: "I don't know" is an accepted answer, so a
    learner who writes it has left nothing blank, and one failed check plus one blank is 2 too.
    ``typed``: the learner types the answers (the subject asks for typed ones), so they send those, not a photo."""
    r = _range_text(three)
    return ("If 2 of items %s have a failed check, an “I don't know” or an empty box: "
            "stop and send %s %s." % (r, "your answers to" if typed else "a photo of", r))


def gate_text_always(three, typed=False):
    """The stop at mastery 0-1 (a block's gate "always"): every learner sends these three for marking,
    so a wrong idea is caught before it is practised through the rest of the block."""
    r = _range_text(three)
    return "Stop here and send %s items %s. Go on once I've marked them." % (
        "your answers to" if typed else "a photo of", r)


def typed_answers(answer_form):
    """True when the subject's ``format.answer_form`` is "typed" (the language profile's default)."""
    return _s(answer_form).strip().lower() == "typed"


def typed_line(any_check, least_sure):
    """How typed answers come back: one message (or a file) per sheet, sent when the learner stops,
    so nothing on the sheet is discussed while it is being worked (sheets.md section 8)."""
    return ("Type your answers, numbered as on the sheet%s; when you stop, send them in one message (or a "
            "text file) with the start and stop times%s."
            % (", each with its check" if any_check else "", " and the Least-sure line" if least_sure else ""))


def gate_position(block, its):
    """Where a drills block's failure gate goes: after the block's ``gate_after`` item (lint L6 keeps
    it at the third item or later, with 2 after it), else after its third item. It covers the three
    items that end there, so at mastery 0–1 (gate_after: the 4th) it skips the worked item 1."""
    ns = [it.get("n") for it in its]
    ga = block.get("gate_after")
    if ga is not None and ga in ns and ns.index(ga) + 1 >= 3:
        return ns.index(ga) + 1
    return 3


def _box_mm(spec, item, ask):
    """Answer-box height in mm (0: no box): the ask's box_mm, its answer_form (or the
    item's), a label asking for a letter, number or one word, the sheet's form, the layer."""
    v = ask.get("box_mm")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and (v == 0 or 8 <= v <= 250):
        return int(v)
    form = _s(ask.get("answer_form") or item.get("answer_form")).strip().lower()
    if form in FORM_MM:
        return FORM_MM[form]
    if SMALL_LABEL_RE.search(_s(ask.get("label"))):
        return SMALL_BOX_MM
    form = _s(spec.get("answer_form")).lower()
    if form in ("long", "essay", "extended"):
        return 80
    if form == "code":
        return 50
    return BOX_MM.get(item.get("layer"), BOX_MM_DEFAULT)


def scaffold_model(value):
    """An item's scaffold for the templates: {"lines": [labels]}, {"columns": [labels], "rows": N}, or None."""
    if not schema.scaffold_ok(value):
        return None
    if isinstance(value, list):
        return {"lines": [_s(v).strip() for v in value]}
    return {"columns": [_s(c).strip() for c in value["columns"]], "rows": int(value["rows"])}


def scaffold_texts(value):
    """The words a scaffold prints (its labels or column heads), for the checks that read visible text."""
    if isinstance(value, list):
        return [_s(v) for v in value]
    if isinstance(value, dict) and isinstance(value.get("columns"), list):
        return [_s(c) for c in value["columns"]]
    return []


def is_code_sheet(spec, profile=None):
    if profile == "code" or _s(spec.get("answer_form")).lower() == "code":
        return True
    items = _items(spec)
    return bool(items) and all(it.get("layer") == "code" for it in items)


# ==========================================================================
# The document model (shared by every format)
# ==========================================================================

def rules(spec, tools, fmt="html", profile=None, reference_sheet=False, answer_form=None):
    """The rules box lines, in order (the wording depends on the sheet type and profile).

    ``reference_sheet`` (the subject's ``format.reference_sheet``): the exam hands out a
    formula sheet, so a closed-book sheet allows a clean copy of it, as the exam does.
    ``answer_form`` (the subject's ``format.answer_form``): "typed" asks for the answers
    typed and sent in one message when the learner stops, in every format, not paper.
    """
    t = spec.get("type")
    items = _items(spec)
    code = is_code_sheet(spec, profile)
    any_check = any(a.get("check") for it in items for a in _asks(it))
    minutes = _minutes_int(spec.get("est_min"))
    formula_sheet = reference_sheet and t not in IN_VIEW_TYPES   # the closed-book sheets
    out = []
    if t == "theory":
        out.append("Read this sheet, then do the pencil questions at the end with it open. "
                   "The drills that follow are closed book.")
    elif t == "example":
        out.append("Read this sheet once, doing the pencil items as you meet them. Then close it: "
                   "the questions that follow are closed book.")
    elif t == "external":
        out.append("Read the pages listed below, then close the book. The pencil items are closed book: "
                   "no notes, no book, no search.")
    elif t == "repair":
        out.append("Read the fix once, with the page open, doing its pencil items as you meet them. "
                   "Then close it: anything after it is closed book.")
    else:
        # Drills are done in a session with Claude, who gives hints: "no other AI".
        closed = "Closed book: no notes, no book, no search, no %sAI." % ("other " if t == "drills" else "")
        if formula_sheet:
            closed += " You may use a clean copy of the exam's formula sheet, with nothing written on it."
        out.append(closed)
    if code:
        out.append("Write your code in your editor, one file or answer for each question; send the files "
                   "(or paste them) when you stop.")
    elif typed_answers(answer_form):
        out.append(typed_line(any_check, spec.get("least_sure") is True))
    elif fmt == "md":
        out.append("Answer on paper (or in a typed file), one answer for each box.")
    else:
        out.append("Answer on paper, one answer in each box.")
    if code:
        check_how = ("Work backwards from it: work out the output for one input by hand, then run it and "
                     "compare, or trace one case through line by line.")
    else:
        check_how = ("Work backwards from it: put it back in, rebuild the total, or test the "
                     "definition you used against the question's words.")
    as_exam = t == "mock" or bool(items) and all(_s(it.get("origin")).startswith("official:") for it in items)
    every_check = all(a.get("check") for it in items for a in _asks(it))
    if as_exam and not any_check:
        out.append(EXAM_CHECK_LINE)
    elif every_check:
        out.append("Write the check beside each answer. " + check_how)
    else:
        out.append("Write the check beside each answer where a Check line is printed. " + check_how)
    if any_check and spec.get("least_sure") is True:
        # One line: the ✗ records the failed check (graded `failed`), and leaving the check as it is
        # stops a learner reworking it until it agrees, which hides the slip it found.
        out.append("If a check fails and you can't see why within a minute, mark it ✗ or “no”, leave your "
                   "answer and the check as they are, put its number on the Least-sure line and go on: "
                   "I'll show you where at marking.")
    # One line for "can't do it": the hint offer shares the "I don't know" line, to keep the box short.
    out.append("“I don't know” is always an accepted answer." + (" " + STUCK_LINE if t in HINT_TYPES else ""))
    if minutes and t in THEORY_BEARING:
        # A sheet read with the page open is read in full: a first reading of a new topic that
        # stops at the estimate leaves the drills with nothing to stand on.
        timing = "Allow about %d minute%s, and read it all even if it takes longer." % (
            minutes, "" if minutes == 1 else "s")
    elif minutes:
        timing = "Stop after %d minute%s." % (minutes, "" if minutes == 1 else "s")
    else:
        timing = "Stop when the time set for this sheet is up."
    if spec.get("least_sure") is True:
        timing += " " + LEAST_SURE_RULE
    out.append(timing)
    allowed = _s(tools).strip().rstrip(".") or "none"
    if formula_sheet:
        allowed = "the exam's formula sheet" if allowed.lower() == "none" else allowed + ", the exam's formula sheet"
    out.append("Tools allowed: %s." % allowed)
    out.append(V_RULE)
    return out


def build_model(spec, date=None, tools=None, fmt="html", profile=None, reference_sheet=False, sheet_code=None,
                answer_form=None):
    """Everything a template shows, as plain strings. No key content ever enters here.

    ``date`` None means today; ``False`` prints a blank date line to fill in. ``sheet_code`` (the
    sheet row's neutral code, never a topic word) ends the header line. ``answer_form`` "typed":
    the rules box and the failure gates ask for typed answers, not paper and photos.
    """
    typed = typed_answers(answer_form)
    t = spec.get("type")
    blank = date is False
    d = None if blank else (dates.to_date(date) if date else dates.today())
    tools = tools if tools not in (None, "") else (spec.get("tools") or "none")
    n_asks = ask_count(spec)
    est = spec.get("est_min")
    meta = "About %s min · %d question%s · %s" % (_num(est), n_asks, "" if n_asks == 1 else "s", provenance(spec))
    if _s(sheet_code).strip():
        meta += " · Sheet %s" % _s(sheet_code).strip()

    items = _items(spec)
    by_n = {}
    for it in items:
        by_n.setdefault(it.get("n"), it)
    groups, used = [], set()
    for b in spec.get("blocks") or []:
        if not isinstance(b, dict):
            continue
        its = []
        for n in b.get("items") or []:
            key = n
            if key in by_n and key not in used:
                its.append(by_n[key])
                used.add(key)
        if not its:
            continue
        gate, gate_at = None, None
        if t == "drills" and len(its) >= 3:
            gate_at = gate_position(b, its)
            three = [it.get("n") for it in its[gate_at - 3:gate_at]]
            gate = gate_text_always(three, typed) if b.get("gate") == "always" else gate_text(three, typed)
        groups.append({"title": _s(b.get("title")).strip() or None, "items": its, "gate": gate, "gate_at": gate_at})
    rest = [it for it in items if it.get("n") not in used]
    if rest:
        groups.append({"title": None, "items": rest, "gate": None, "gate_at": None})

    model_groups = []
    for g in groups:
        mitems = []
        for it in g["items"]:
            masks = []
            for a in _asks(it):
                hint = _s(a.get("check_hint")).strip() or None
                masks.append({"id": _s(a.get("id")), "label": _s(a.get("label")).strip(),
                              "check": bool(a.get("check")), "hint": hint if a.get("check") else None,
                              "box_mm": _box_mm(spec, it, a)})
            keep = len(_s(it.get("text"))) <= KEEP_MAX_CHARS and len(masks) <= 2
            mitems.append({"n": _s(it.get("n")), "paras": segments(it.get("text")), "asks": masks, "keep": keep,
                           "scaffold": scaffold_model(it.get("scaffold"))})
        model_groups.append({"title": g["title"], "items": mitems, "gate": g["gate"], "gate_at": g["gate_at"]})

    theory = None
    th = spec.get("theory")
    if isinstance(th, dict) and t in THEORY_BEARING:
        words = []
        for w in th.get("words") or []:
            if isinstance(w, dict) and _s(w.get("term")).strip():
                words.append({"term": _s(w.get("term")).strip(), "gloss": _s(w.get("gloss")).strip(),
                              "def": _s(w.get("def")).strip()})
        sections = []
        for sec in th.get("sections") or []:
            if isinstance(sec, dict):
                kind = _s(sec.get("kind")) or "text"
                paras = segments(sec.get("body"))
                if kind == "prequestion":
                    paras = paras + segments(GUESS_LINE)
                sections.append({"kind": kind, "title": _s(sec.get("title")).strip(), "paras": paras})
        theory = {
            "floor": [_s(f).strip() for f in (th.get("floor") or []) if _s(f).strip()],
            "words": words,
            "sections": sections,
            "pages": _s(th.get("pages")).strip() or None,
        }

    close_line = None
    if t in ("theory", "external"):
        close_line = CLOSE_LINE_THEORY
    elif t == "example":
        close_line = CLOSE_LINE_EXAMPLE

    return {
        "type": t,
        "title": _s(spec.get("title")).strip() or "Sheet",
        "date_line": BLANK_DATE if d is None else date_line(d),
        "date": "" if d is None else d.isoformat(),
        "meta": meta,
        "provenance": provenance(spec),
        "rules": rules(spec, tools, fmt=fmt, profile=profile, reference_sheet=reference_sheet,
                       answer_form=answer_form),
        "theory": theory,
        "groups": model_groups,
        "least_sure": bool(spec.get("least_sure")),
        "close_line": close_line,
    }


def visible_texts(spec):
    """Every learner-visible string that comes from the spec (for the key-leak check).

    The fixed template wording (rules box, labels) is left out: it is the same
    on every sheet and is not the question.
    """
    out = [_s(spec.get("title"))]
    for b in spec.get("blocks") or []:
        if isinstance(b, dict):
            out.append(_s(b.get("title")))
    for it in _items(spec):
        out.append(_s(it.get("text")))
        out.extend(scaffold_texts(it.get("scaffold")))
        for a in _asks(it):
            out.append(_s(a.get("label")))
            out.append(_s(a.get("check_hint")))
    th = spec.get("theory")
    if isinstance(th, dict):
        out.extend(_s(f) for f in (th.get("floor") or []))
        for w in th.get("words") or []:
            if isinstance(w, dict):
                out.extend([_s(w.get("term")), _s(w.get("gloss")), _s(w.get("def"))])
        for sec in th.get("sections") or []:
            if isinstance(sec, dict):
                out.extend([_s(sec.get("title")), _s(sec.get("body"))])
        out.append(_s(th.get("pages")))
    return [x for x in out if x.strip()]


# ==========================================================================
# Templates
# ==========================================================================

def template_text(fmt):
    name = {"html": "html/sheet.html", "typst": "typ/sheet.typ", "md": "md/sheet.md", "latex": "tex/sheet.tex"}[fmt]
    text = fio.read_text(TEMPLATES_DIR / name)
    if text is None:
        from lib import DataError
        raise DataError("Missing skill asset: assets/templates/%s" % name)
    return text


def _lang(lang):
    lang = _s(lang).strip().lower()
    return lang if re.match(r"^[a-z]{2,3}$", lang) else "en"


# ---- HTML -------------------------------------------------------------------

def _e(text):
    return _html.escape(_s(text), quote=True)


def _html_line(line):
    out = []
    for kind, t in inline_parts(line):
        if kind == "code":
            out.append("<code>%s</code>" % _e(t))
        elif kind == "math":
            out.append('<span class="math">%s</span>' % _e(math_text(t)))
        elif kind == "display":
            out.append('<span class="math display">%s</span>' % _e(math_text(t)))
        else:
            out.append(_e(t))
    return "".join(out)


def _html_text(text):
    """A plain field (a title, a floor line, a word, a hint): escaped, with its maths read out."""
    out = []
    for kind, t in split_math(_s(text)):
        if kind == "text":
            out.append(_e(t))
        else:
            out.append('<span class="math%s">%s</span>' % (" display" if kind == "display" else "", _e(math_text(t))))
    return "".join(out)


def _html_table(blk):
    rows = blk["rows"]
    o = ['<table class="info">\n']
    if blk["header"]:
        o.append("<thead><tr>%s</tr></thead>\n" % "".join('<th scope="col">%s</th>' % _html_line(c) for c in rows[0]))
        rows = rows[1:]
    o.append("<tbody>\n")
    o.extend("<tr>%s</tr>\n" % "".join("<td>%s</td>" % _html_line(c) for c in r) for r in rows)
    o.append("</tbody>\n</table>\n")
    return "".join(o)


def _html_paras(paras, cls=None):
    attr = ' class="%s"' % cls if cls else ""
    out = []
    for blk in paras:
        if isinstance(blk, dict) and blk.get("kind") == "code":
            lang = ' data-lang="%s"' % _e(blk["lang"]) if blk.get("lang") else ""
            out.append('<pre class="code"%s><code>%s</code></pre>\n' % (lang, _e(blk["text"])))
            continue
        if isinstance(blk, dict) and blk.get("kind") == "table":
            out.append(_html_table(blk))
            continue
        lines = blk["lines"] if isinstance(blk, dict) else blk
        out.append("<p%s>%s</p>\n" % (attr, "<br>".join(_html_line(ln) for ln in lines)))
    return "".join(out)


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", _s(text).lower()).strip("-") or "x"


def _html_scaffold(sc):
    """Working lines, or an empty table, for the learner's steps (not a question)."""
    if "lines" in sc:
        rows = "".join('<p class="line"><span>%s</span> <span class="fill" aria-hidden="true"></span></p>\n'
                       % _html_line(ln) for ln in sc["lines"])
        return '<div class="scaffold" role="group" aria-label="Working">\n%s</div>\n' % rows
    head = "".join("<th scope=\"col\">%s</th>" % _html_line(c) for c in sc["columns"])
    body = "".join("<tr>%s</tr>\n" % ("<td></td>" * len(sc["columns"])) for _ in range(sc["rows"]))
    return ('<table class="scaffold grid" aria-label="Working">\n<thead><tr>%s</tr></thead>\n<tbody>\n%s'
            '</tbody>\n</table>\n' % (head, body))


def render_html(spec, date=None, tools=None, lang="en", profile=None, reference_sheet=False,
                sheet_code=None, answer_form=None):
    m = build_model(spec, date=date, tools=tools, fmt="html", profile=profile, reference_sheet=reference_sheet,
                    sheet_code=sheet_code, answer_form=answer_form)
    o = []
    o.append('<main aria-labelledby="sheet-title">\n')
    o.append('<header class="sheet-head">\n')
    if m["date"]:
        when = '<time datetime="%s">%s</time>' % (_e(m["date"]), _e(m["date_line"]))
    else:
        when = _e(m["date_line"])
    o.append('<div class="head-row"><h1 id="sheet-title">%s</h1>'
             '<p class="when">%s</p></div>\n' % (_html_text(m["title"]), when))
    o.append('<p class="meta">%s</p>\n' % _e(m["meta"]))
    o.append('</header>\n')

    o.append('<section class="rules" aria-labelledby="rules-h">\n<h2 id="rules-h">Rules</h2>\n<ul>\n')
    for r in m["rules"]:
        cls = ' class="v-rule"' if r == V_RULE else ""
        o.append("<li%s>%s</li>\n" % (cls, _e(r)))
    o.append("</ul>\n</section>\n")

    o.append('<p class="line start"><span class="num">0.</span> <span>%s</span> '
             '<span class="fill short" aria-hidden="true"></span></p>\n' % _e(START_LABEL))

    th = m["theory"]
    if th:
        if th["floor"]:
            o.append('<section class="floor" aria-labelledby="floor-h">\n<h2 id="floor-h">Before this sheet</h2>\n<ul>\n')
            o.extend("<li>%s</li>\n" % _html_text(f) for f in th["floor"])
            o.append("</ul>\n</section>\n")
        if th["pages"]:
            o.append('<section class="pages" aria-labelledby="pages-h">\n<h2 id="pages-h">Read</h2>\n'
                     '<p>%s</p>\n</section>\n' % _html_text(th["pages"]))
        if th["words"]:
            o.append('<section class="words" aria-labelledby="words-h">\n<h2 id="words-h">Words on this sheet</h2>\n<dl>\n')
            for w in th["words"]:
                gloss = ' <span class="gloss">(%s)</span>' % _html_text(w["gloss"]) if w["gloss"] else ""
                o.append("<dt>%s%s</dt><dd>%s</dd>\n" % (_html_text(w["term"]), gloss, _html_text(w["def"])))
            o.append("</dl>\n</section>\n")
        for i, sec in enumerate(th["sections"], start=1):
            hid = "sec-%d" % i
            o.append('<section class="sec sec-%s" aria-labelledby="%s">\n' % (_e(_slug(sec["kind"])), hid))
            title = sec["title"] or SECTION_TITLES.get(sec["kind"], "Notes")
            o.append('<h2 id="%s">%s</h2>\n' % (hid, _html_text(title)))
            o.append(_html_paras(sec["paras"]))
            o.append("</section>\n")

    for gi, g in enumerate(m["groups"], start=1):
        if g["title"]:
            o.append('<section class="block" aria-labelledby="blk-%d">\n<h2 id="blk-%d">%s</h2>\n'
                     % (gi, gi, _html_text(g["title"])))
        else:
            o.append('<section class="block" aria-label="Questions">\n')
        for idx, it in enumerate(g["items"], start=1):
            qid = "q-%s" % _slug(it["n"])
            o.append('<article class="item%s" aria-labelledby="%s">\n' % (" keep" if it["keep"] else "", qid))
            o.append('<h3 id="%s" class="qnum"><span class="sr-only">Question </span>%s.</h3>\n'
                     % (qid, _e(it["n"])))
            o.append('<div class="qbody">\n')
            if it["paras"]:
                o.append('<div class="stem">\n%s</div>\n' % _html_paras(it["paras"]))
            if it["scaffold"]:
                o.append(_html_scaffold(it["scaffold"]))
            for a in it["asks"]:
                aid = "a-%s" % _slug(a["id"])
                o.append('<div class="ask" role="group" aria-labelledby="%s">\n' % aid)
                o.append('<p class="ask-label" id="%s"><span class="ask-id">%s</span> %s</p>\n'
                         % (aid, _e(a["id"]), _html_line(a["label"])))
                if a["box_mm"]:
                    o.append('<div class="box" style="min-height:%dmm" aria-hidden="true"></div>\n' % a["box_mm"])
                if a["check"]:
                    o.append('<p class="check"><span>%s</span> <span class="fill" aria-hidden="true"></span></p>\n'
                             % _e(CHECK_LABEL))
                    if a["hint"]:
                        o.append('<p class="hint">%s</p>\n' % _html_text(a["hint"]))
                o.append("</div>\n")
            o.append("</div>\n</article>\n")
            if g["gate"] and idx == g["gate_at"]:
                o.append('<p class="gate" role="note">%s</p>\n' % _e(g["gate"]))
        o.append("</section>\n")

    o.append('<section class="end" aria-label="End of sheet">\n')
    o.append('<p class="line"><span>%s</span> <span class="fill short" aria-hidden="true"></span></p>\n' % _e(STOP_LABEL))
    if m["least_sure"]:
        o.append('<p class="line"><span>%s</span> <span class="fill" aria-hidden="true"></span></p>\n'
                 % _e(LEAST_SURE_LABEL))
    if m["close_line"]:
        o.append('<p class="close-line"><strong>%s</strong></p>\n' % _e(m["close_line"]))
    o.append("</section>\n</main>")

    title = plain_text(m["title"]) + (" · " + m["date_line"] if m["date"] else "")
    return Template(template_text("html")).substitute(lang=_e(_lang(lang)), title=_e(title), body="".join(o))


# ---- typst ------------------------------------------------------------------

def ts(text):
    """A typst string literal: nothing inside it is read as markup."""
    s = _s(text).replace("\t", " ")
    s = "".join(ch for ch in s if ch == "\n" or ord(ch) >= 32)
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return '"' + s + '"'


def _tl(text):
    """Markup for one plain line: an embedded string literal followed by a space."""
    return "#" + ts(text) + " "


def _typ_line(line):
    parts = []
    for kind, t in inline_parts(line):
        if kind == "code":
            parts.append("#raw(%s)" % ts(t))
        elif kind == "math":
            parts.append("#" + ts(math_text(t)))
        elif kind == "display":
            parts.append("#align(center, %s)" % ts(math_text(t)))
        else:
            parts.append("#" + ts(t))
    return "".join(parts)


def _typ_table(blk):
    rows = blk["rows"]
    n = len(rows[0])
    cells = []
    for k, r in enumerate(rows):
        for c in r:
            cell = _typ_line(c)
            cells.append("[#strong[%s]]" % cell if (blk["header"] and k == 0) else "[%s]" % cell)
    return ("#align(center, table(columns: %d, inset: 6pt, stroke: 0.5pt + luma(150), align: left, %s))\n\n"
            % (n, ", ".join(cells)))


def _typ_paras(paras):
    out = []
    for blk in paras:
        if isinstance(blk, dict) and blk.get("kind") == "code":
            lang = (", lang: %s" % ts(blk["lang"])) if blk.get("lang") else ""
            out.append("#raw(block: true%s, %s)\n\n" % (lang, ts(blk["text"])))
            continue
        if isinstance(blk, dict) and blk.get("kind") == "table":
            out.append(_typ_table(blk))
            continue
        lines = blk["lines"] if isinstance(blk, dict) else blk
        out.append(" #linebreak() ".join(_typ_line(ln) for ln in lines) + "\n\n")
    return "".join(out)


def _typ_scaffold(sc):
    """Working lines, or an empty table, for the learner's steps (not a question)."""
    if "lines" in sc:
        return "".join("%s #fillin(1fr)\n\n" % _typ_line(ln) for ln in sc["lines"])
    n = len(sc["columns"])
    cells = ["[#strong[%s]]" % _typ_line(c) for c in sc["columns"]] + ["[#v(1.2em)]"] * (n * sc["rows"])
    return ("#table(columns: (%s), inset: 6pt, stroke: 0.6pt + luma(40), %s)\n\n"
            % (", ".join(["1fr"] * n) + ("," if n == 1 else ""), ", ".join(cells)))


def render_typst(spec, date=None, tools=None, lang="en", profile=None, reference_sheet=False,
                 sheet_code=None, answer_form=None):
    m = build_model(spec, date=date, tools=tools, fmt="pdf", profile=profile, reference_sheet=reference_sheet,
                    sheet_code=sheet_code, answer_form=answer_form)
    o = []
    o.append("#grid(columns: (1fr, auto), column-gutter: 12pt, align: (left + bottom, right + bottom),\n")
    o.append("  [#heading(level: 1)[%s]],\n" % _tl(plain_text(m["title"])).strip())
    o.append("  [#text(size: 11pt)[%s]],\n)\n" % _tl(m["date_line"]).strip())
    o.append("#text(size: 10.5pt)[%s]\n\n" % _tl(m["meta"]).strip())

    o.append("#boxed[\n  #strong[Rules]\n  #list(\n")
    for r in m["rules"]:
        o.append("    [%s],\n" % _tl(r).strip())
    o.append("  )\n]\n\n")

    o.append("#v(4pt)\n#strong[#\"0.\"] %s #fillin(40mm)\n\n" % _tl(START_LABEL).strip())

    th = m["theory"]
    if th:
        if th["floor"]:
            o.append("#boxed[\n  #strong[Before this sheet]\n  #list(\n")
            o.extend("    [%s],\n" % _tl(plain_text(f)).strip() for f in th["floor"])
            o.append("  )\n]\n\n")
        if th["pages"]:
            o.append("#boxed[#strong[Read:] %s]\n\n" % _tl(plain_text(th["pages"])).strip())
        if th["words"]:
            o.append("#heading(level: 2)[Words on this sheet]\n\n")
            for w in th["words"]:
                gloss = " #emph[(%s)]" % _tl(plain_text(w["gloss"])).strip() if w["gloss"] else ""
                o.append("#strong[%s]%s: %s\n\n" % (_tl(plain_text(w["term"])).strip(), gloss,
                                                     _tl(plain_text(w["def"])).strip()))
        for sec in th["sections"]:
            title = plain_text(sec["title"]) or SECTION_TITLES.get(sec["kind"], "Notes")
            body = _typ_paras(sec["paras"])
            if sec["kind"] in ("rule", "warning"):
                o.append("#boxed[\n#strong[%s]\n\n%s]\n\n" % (_tl(title).strip(), body))
            else:
                o.append("#heading(level: 2)[%s]\n\n%s" % (_tl(title).strip(), body))

    for g in m["groups"]:
        if g["title"]:
            o.append("#heading(level: 2)[%s]\n\n" % _tl(plain_text(g["title"])).strip())
        for idx, it in enumerate(g["items"], start=1):
            if it["keep"]:
                o.append("#block(width: 100%, breakable: false)[\n")
            o.append("#block(width: 100%, above: 14pt, below: 4pt)[\n")
            o.append("#strong[%s] " % _tl(it["n"] + ".").strip())
            o.append(_typ_paras(it["paras"]) or "\n")
            o.append("]\n")
            if it["scaffold"]:
                o.append(_typ_scaffold(it["scaffold"]))
            for a in it["asks"]:
                o.append("#block(width: 100%, breakable: false, above: 6pt, below: 10pt)[\n")
                o.append("#strong[%s] %s\n\n" % (_tl(a["id"]).strip(), _typ_line(a["label"])))
                if a["box_mm"]:
                    o.append("#answer(%dmm)\n\n" % a["box_mm"])
                if a["check"]:
                    o.append("#checkline()\n\n")
                    if a["hint"]:
                        o.append("#hint[%s]\n" % _tl(plain_text(a["hint"])).strip())
                o.append("]\n")
            if it["keep"]:
                o.append("]\n")
            if g["gate"] and idx == g["gate_at"]:
                o.append("#shaded[#strong[%s]]\n\n" % _tl(g["gate"]).strip())

    o.append("#v(10pt)\n#line(length: 100%, stroke: 0.5pt + luma(150))\n\n")
    o.append("%s #fillin(40mm)\n\n" % _tl(STOP_LABEL).strip())
    if m["least_sure"]:
        o.append("%s #fillin(1fr)\n\n" % _tl(LEAST_SURE_LABEL).strip())
    if m["close_line"]:
        o.append("#v(8pt)\n#align(center)[#strong[%s]]\n" % _tl(m["close_line"]).strip())

    return Template(template_text("typst")).substitute(
        title_str=ts(plain_text(m["title"])), lang=_lang(lang), body="".join(o))


# ---- LaTeX ------------------------------------------------------------------

_TEX_ESC = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "#": r"\#", "$": r"\$", "%": r"\%",
            "&": r"\&", "_": r"\_", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
# Starts a new line in a paragraph. \relax stops a following "[" being read as \\'s optional argument.
TEX_NEWLINE = "\\\\\\relax\n"


def tex(text):
    """Learner text for LaTeX: every special character escaped, so none of it is markup."""
    s = "".join(ch for ch in _s(text) if ch == "\n" or ord(ch) >= 32)
    s = "".join(_TEX_ESC.get(ch, ch) for ch in s.replace("\t", " "))
    return re.sub(r"-(?=-)", "-{}", s)   # "--" stays two hyphens, never an en dash


def _tex_code(text):
    return re.sub(r" (?= )", "~", tex(text))


def _tex_math(kind, src, in_cell=False):
    """Maths passed to LaTeX, or, when it isn't safe (math_problem), its Unicode reading as text."""
    if math_problem(src):
        return tex(math_text(src))
    src = _s(src).strip()
    if kind == "display" and not in_cell:
        return "\\[ %s \\]" % src
    return "$%s$" % (("\\displaystyle " + src) if kind == "display" else src)


def _tex_line(line, in_cell=False):
    out = []
    for kind, t in inline_parts(line):
        if kind == "code":
            out.append("\\texttt{%s}" % _tex_code(t))
        elif kind in ("math", "display"):
            out.append(_tex_math(kind, t, in_cell))
        else:
            out.append(tex(t))
    return "".join(out)


def _tex_text(text):
    """A plain field (title, floor line, word, hint): escaped, its maths typeset."""
    return "".join(tex(t) if k == "text" else _tex_math(k, t) for k, t in split_math(_s(text)))


def _display_only(line):
    parts = [p for p in inline_parts(line) if not (p[0] == "text" and not p[1].strip())]
    return bool(parts) and all(k == "display" for k, _ in parts)


def _tex_codeblock(text):
    rows = []
    for ln in _s(text).split("\n"):
        body = ln.lstrip(" ")
        rows.append(("~" * (len(ln) - len(body)) + _tex_code(body)) if body.strip() else "\\mbox{}")
    return "\\begin{codebox}\n%s\n\\end{codebox}\n" % TEX_NEWLINE.join(rows)


def _tex_table(blk):
    rows = blk["rows"]
    n = len(rows[0])
    wide = any(len(plain_text(c)) > 38 for r in rows for c in r) or n > 5
    col = (">{\\raggedright\\arraybackslash}p{%.3f\\linewidth}" % (0.9 / n)) if wide else "l"
    tall = any(re.search(r"\\[dtc]?frac|\\int|\\sum|\\prod|\\sqrt", c) for r in rows for c in r)
    o = ["\\begin{center}\n{\\renewcommand{\\arraystretch}{%s}" % ("2.2" if tall else "1.5"),
         "\\begin{tabular}{%s}" % "|".join([col] * n)]
    for k, r in enumerate(rows):
        o.append(" & ".join(_tex_line(c, in_cell=True) for c in r)
                 + (" \\\\ \\hline" if blk["header"] and k == 0 else " \\\\"))
    o.append("\\end{tabular}}\n\\end{center}\n")
    return "\n".join(o)


def _tex_paras(paras, box_display=False):
    """Paragraphs for LaTeX. ``box_display``: a paragraph of displayed maths only goes in a
    shaded box (theory sections; the user-facing formulas of a sheet)."""
    out = []
    for blk in paras:
        kind = blk.get("kind") if isinstance(blk, dict) else "p"
        if kind == "code":
            out.append(_tex_codeblock(blk["text"]))
            continue
        if kind == "table":
            out.append(_tex_table(blk))
            continue
        lines = blk["lines"] if isinstance(blk, dict) else blk
        body = ""
        for k, ln in enumerate(lines):
            if k:   # \\ next to a display is an error ("no line here to end"): a plain newline there
                prev, cur = inline_parts(lines[k - 1]), inline_parts(ln)
                body += "\n" if prev[-1][0] == "display" or cur[0][0] == "display" else TEX_NEWLINE
            body += _tex_line(ln)
        if box_display and all(_display_only(ln) for ln in lines):
            out.append("\\begin{nbox}\n%s\n\\end{nbox}\n" % body)
        else:
            out.append(body + "\n\n")
    return "".join(out)


def _tex_list(lines):
    return "\\begin{tightlist}\n%s\\end{tightlist}\n" % "".join("\\item\\relax %s\n" % ln for ln in lines)


def _tex_scaffold(sc):
    if "lines" in sc:
        return "".join("\\writeline{%s}\n" % _tex_line(ln) for ln in sc["lines"])
    n = len(sc["columns"])
    col = "p{%.3f\\linewidth}" % (0.92 / n)
    o = ["\\par\\noindent\\begin{tabular}{|%s|}\\hline" % "|".join([col] * n),
         " & ".join("\\textbf{%s}" % _tex_line(c, in_cell=True) for c in sc["columns"]) + " \\\\ \\hline"]
    o += ["\\rule{0pt}{8mm}" + " &" * (n - 1) + " \\\\ \\hline"] * sc["rows"]
    o.append("\\end{tabular}\\par\n")
    return "\n".join(o)


def _keep_mm(it):
    """Room to keep a question with its boxes on one page, in mm (an estimate)."""
    lines = sum(len(b.get("lines") or [1]) if isinstance(b, dict) else 1 for b in it["paras"])
    room = 8 + 6 * lines + sum(a["box_mm"] + (14 if a["check"] else 0) + 8 for a in it["asks"])
    return min(room, 200)


def render_latex(spec, date=None, tools=None, lang="en", profile=None, reference_sheet=False,
                 sheet_code=None, answer_form=None):
    m = build_model(spec, date=date, tools=tools, fmt="pdf", profile=profile, reference_sheet=reference_sheet,
                    sheet_code=sheet_code, answer_form=answer_form)
    o = []
    when = tex(m["date_line"]) if m["date"] else "Date:\\ \\fillin{3.5cm}"
    o.append("\\begin{center}\n{\\LARGE\\bfseries %s}\\par\\smallskip\n{\\small %s\\quad·\\quad %s}\n\\end{center}\n\n"
             % (_tex_text(m["title"]), when, tex(m["meta"])))

    o.append("\\begin{rulesbox}\n\\textbf{Rules}\n\\begin{tightlist}\n")
    for r in m["rules"]:
        o.append("\\item\\relax %s\n" % (("\\textbf{%s}" % tex(r)) if r == V_RULE else tex(r)))
    o.append("\\end{tightlist}\n\\end{rulesbox}\n\n")

    o.append("\\noindent\\textbf{0.}\\ %s\\ \\fillin{4cm}\n\n" % tex(START_LABEL))

    th = m["theory"]
    if th:
        if th["floor"]:
            o.append("\\begin{nbox}\n\\textbf{Before this sheet}\n%s\\end{nbox}\n\n"
                     % _tex_list([_tex_text(f) for f in th["floor"]]))
        if th["pages"]:
            o.append("\\begin{nbox}\n\\textbf{Read:}\\ %s\n\\end{nbox}\n\n" % _tex_text(th["pages"]))
        if th["words"]:
            o.append("\\sect{Words on this sheet}\n")
            for w in th["words"]:
                gloss = " \\textit{(%s)}" % _tex_text(w["gloss"]) if w["gloss"] else ""
                o.append("\\noindent\\textbf{%s}%s\\enspace —\\enspace %s\\par\n"
                         % (_tex_text(w["term"]), gloss, _tex_text(w["def"])))
            o.append("\n")
        for k, sec in enumerate(th["sections"], start=1):
            title = "%d\\quad %s" % (k, _tex_text(sec["title"] or SECTION_TITLES.get(sec["kind"], "Notes")))
            if sec["kind"] == "rule":
                o.append("\\sect{%s}\n\\begin{nbox}\n%s\\end{nbox}\n\n" % (title, _tex_paras(sec["paras"]).rstrip("\n") + "\n"))
            elif sec["kind"] == "warning":
                o.append("\\warnsect{%s}\n%s" % (title, _tex_paras(sec["paras"], box_display=True)))
            else:
                o.append("\\sect{%s}\n%s" % (title, _tex_paras(sec["paras"], box_display=True)))

    for g in m["groups"]:
        if g["title"]:
            o.append("\\sect{%s}\n" % _tex_text(g["title"]))
        for idx, it in enumerate(g["items"], start=1):
            if it["keep"]:
                o.append("\\needspace{%dmm}\n" % _keep_mm(it))
            o.append("\\begin{qitem}{%s.}\n" % tex(it["n"]))
            o.append(_tex_paras(it["paras"]) or "\\mbox{}\n\n")
            if it["scaffold"]:
                o.append(_tex_scaffold(it["scaffold"]))
            for a in it["asks"]:
                o.append("\\asklabel{%s}{%s}\n" % (tex(a["id"]), _tex_line(a["label"])))
                if a["box_mm"]:
                    o.append("\\answerbox{%dmm}\n" % a["box_mm"])
                if a["check"]:
                    o.append("\\checkline\n")
                    if a["hint"]:
                        o.append("\\hint{%s}\n" % _tex_text(a["hint"]))
            o.append("\\end{qitem}\n\n")
            if g["gate"] and idx == g["gate_at"]:
                o.append("\\begin{gatebox}\n%s\n\\end{gatebox}\n\n" % tex(g["gate"]))

    o.append("\\par\\bigskip\\noindent\\rule{\\linewidth}{0.4pt}\\par\n")
    o.append("\\noindent %s\\ \\fillin{4cm}\\par\n" % tex(STOP_LABEL))
    if m["least_sure"]:
        o.append("\\writeline{%s}\n" % tex(LEAST_SURE_LABEL))
    if m["close_line"]:
        o.append("\\begin{center}\\bfseries %s\\end{center}\n" % tex(m["close_line"]))

    return Template(template_text("latex")).substitute(body="".join(o))


# ---- Markdown ---------------------------------------------------------------

def _md_escape(text):
    """Keep learner text literal in Markdown (no emphasis, headings or links)."""
    s = _s(text)
    s = re.sub(r"([\\`*_{}\[\]<>#|$~])", r"\\\1", s)
    s = re.sub(r"^(\s*)([-+])(\s)", r"\1\\\2\3", s)
    s = re.sub(r"^(\s*\d+)\.(\s)", r"\1\\.\2", s)
    return s


def _md_line(line):
    out = []
    for kind, t in inline_parts(line):
        if kind == "code":
            ticks = "`" * (max([len(r) for r in re.findall(r"`+", t)] or [0]) + 1)
            pad = " " if t.startswith("`") or t.endswith("`") else ""
            out.append("%s%s%s%s%s" % (ticks, pad, t, pad, ticks))
        elif kind == "math":
            out.append("$%s$" % t)
        elif kind == "display":
            out.append("$$%s$$" % t)
        else:
            out.append(_md_escape(t))
    return "".join(out)


def _md_text(text):
    """A plain field: escaped, its maths kept as $...$ source (most Markdown viewers typeset it)."""
    return "".join(_md_escape(t) if k == "text" else ("$%s$" if k == "math" else "$$%s$$") % t
                   for k, t in split_math(_s(text)))


def _md_table(blk):
    rows = blk["rows"]

    def cell(c):   # a bar in a cell's maths or code would end the cell: escape it there too
        return "".join(_md_escape(t) if k == "text" else _md_line(
            ("`%s`" if k == "code" else "$%s$" if k == "math" else "$$%s$$") % t).replace("|", "\\|")
            for k, t in inline_parts(c))

    head = rows[0] if blk["header"] else [""] * len(rows[0])
    body = rows[1:] if blk["header"] else rows
    out = ["| " + " | ".join(cell(c) for c in head) + " |", "|" + "|".join(["---"] * len(head)) + "|"]
    out += ["| " + " | ".join(cell(c) for c in r) + " |" for r in body]
    return "\n".join(out) + "\n\n"


def _md_paras(paras):
    out = []
    for blk in paras:
        if isinstance(blk, dict) and blk.get("kind") == "code":
            fence = "`" * max(3, max([len(r) for r in re.findall(r"`+", blk["text"])] or [0]) + 1)
            out.append("%s%s\n%s\n%s\n\n" % (fence, blk.get("lang") or "", blk["text"], fence))
            continue
        if isinstance(blk, dict) and blk.get("kind") == "table":
            out.append(_md_table(blk))
            continue
        lines = blk["lines"] if isinstance(blk, dict) else blk
        out.append("  \n".join(_md_line(ln) for ln in lines) + "\n\n")
    return "".join(out)


def _md_scaffold(sc):
    """Working lines, or an empty table, for the learner's steps (not a question)."""
    if "lines" in sc:
        return "".join("%s ______________________  \n" % _md_line(ln) for ln in sc["lines"]) + "\n"
    head = "| " + " | ".join(_md_line(c) for c in sc["columns"]) + " |\n"
    rule = "|" + "|".join(["---"] * len(sc["columns"])) + "|\n"
    rows = ("|" + "|".join(["   "] * len(sc["columns"])) + "|\n") * sc["rows"]
    return head + rule + rows + "\n"


def render_markdown(spec, date=None, tools=None, lang="en", profile=None, reference_sheet=False,
                    sheet_code=None, answer_form=None):
    m = build_model(spec, date=date, tools=tools, fmt="md", profile=profile, reference_sheet=reference_sheet,
                    sheet_code=sheet_code, answer_form=answer_form)
    o = []
    o.append("**0.** %s ____\n\n" % START_LABEL)
    th = m["theory"]
    if th:
        if th["floor"]:
            o.append("## Before this sheet\n\n")
            o.extend("- %s\n" % _md_text(f) for f in th["floor"])
            o.append("\n")
        if th["pages"]:
            o.append("**Read:** %s\n\n" % _md_text(th["pages"]))
        if th["words"]:
            o.append("## Words on this sheet\n\n")
            for w in th["words"]:
                gloss = " *(%s)*" % _md_text(w["gloss"]) if w["gloss"] else ""
                o.append("- **%s**%s: %s\n" % (_md_text(w["term"]), gloss, _md_text(w["def"])))
            o.append("\n")
        for sec in th["sections"]:
            title = sec["title"] or SECTION_TITLES.get(sec["kind"], "Notes")
            if sec["kind"] in ("rule", "warning"):
                o.append("> **%s**\n>\n" % _md_text(title))
                for blk in sec["paras"]:
                    if blk.get("kind") in ("code", "table"):
                        body = _md_paras([blk]).rstrip("\n")
                        o.append("".join("> " + ln + "\n" for ln in body.split("\n")) + ">\n")
                        continue
                    o.append(">" + "  \n>".join(" " + _md_line(ln) for ln in blk["lines"]) + "\n>\n")
                o.append("\n")
            else:
                o.append("## %s\n\n%s" % (_md_text(title), _md_paras(sec["paras"])))

    for g in m["groups"]:
        if g["title"]:
            o.append("## %s\n\n" % _md_text(g["title"]))
        for idx, it in enumerate(g["items"], start=1):
            o.append("**%s.** " % _md_escape(it["n"]))
            body = _md_paras(it["paras"])
            o.append(body if body else "\n\n")
            if it["scaffold"]:
                o.append(_md_scaffold(it["scaffold"]))
            for a in it["asks"]:
                if a["box_mm"]:
                    o.append("- **%s** %s  \n  Answer: ______________________  \n"
                             % (_md_escape(a["id"]), _md_line(a["label"])))
                else:
                    o.append("- **%s** %s  \n" % (_md_escape(a["id"]), _md_line(a["label"])))
                if a["check"]:
                    hint = " *(%s)*" % _md_text(a["hint"]) if a["hint"] else ""
                    o.append("  %s ______________________%s\n" % (CHECK_LABEL, hint))
            o.append("\n")
            if g["gate"] and idx == g["gate_at"]:
                o.append("> **%s**\n\n" % _md_escape(g["gate"]))
    o.append("---\n\n%s ____\n\n" % STOP_LABEL)
    if m["least_sure"]:
        o.append("%s ____\n\n" % LEAST_SURE_LABEL)
    if m["close_line"]:
        o.append("**%s**\n" % m["close_line"])

    rules_md = "".join("> - %s\n" % _md_escape(r) for r in m["rules"])
    return Template(template_text("md")).substitute(
        title=_md_text(m["title"]), date_line=m["date_line"], meta=_md_escape(m["meta"]),
        rules=rules_md.rstrip("\n"), body="".join(o).rstrip("\n"))


# ==========================================================================
# PDF backends
# ==========================================================================

def find_typst():
    return shutil.which("typst")


def find_browsers():
    """Chrome, Chromium or Edge executables, most likely first."""
    if os.environ.get("INDELIBLE_NO_BROWSER"):
        return []
    names = []
    home = Path(os.path.expanduser("~"))
    if sys.platform == "darwin":
        for app, exe in (("Google Chrome", "Google Chrome"), ("Chromium", "Chromium"),
                         ("Microsoft Edge", "Microsoft Edge"), ("Google Chrome Canary", "Google Chrome Canary")):
            for base in (Path("/Applications"), home / "Applications"):
                names.append(str(base / (app + ".app") / "Contents" / "MacOS" / exe))
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                names.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
                names.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
                names.append(str(Path(base) / "Chromium" / "Application" / "chrome.exe"))
    for exe in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                "microsoft-edge", "microsoft-edge-stable", "msedge", "chrome"):
        found = shutil.which(exe)
        if found:
            names.append(found)
    out = []
    for n in names:
        if n not in out and Path(n).is_file():
            out.append(n)
    return out


def find_chrome():
    found = find_browsers()
    return found[0] if found else None


def pdf_complete(pdf):
    try:
        with open(str(pdf), "rb") as fh:
            head = fh.read(5)
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 2048))
            tail = fh.read()
        return head.startswith(b"%PDF") and b"%%EOF" in tail
    except OSError:
        return False


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                pass


def _run_until_pdf(cmd, pdf, timeout):
    """Run a headless browser until the PDF is complete, then stop it.

    Some Chrome builds write the PDF and then keep running, so waiting for the
    process to exit is not enough.
    """
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL)
    except OSError:
        return False
    deadline = time.time() + timeout
    ok = False
    last_size = -1
    try:
        while time.time() < deadline:
            if pdf.exists() and pdf_complete(pdf):
                size = pdf.stat().st_size
                if size == last_size:  # stable across two polls: fully written
                    ok = True
                    break
                last_size = size
            elif proc.poll() is not None:
                ok = pdf.exists() and pdf_complete(pdf)
                break
            time.sleep(0.2)
    finally:
        _stop(proc)
    return ok


def compile_typst(src, pdf, exe=None, timeout=RENDER_TIMEOUT_S):
    """``typst compile src pdf`` into a temp file, then moved into place. Returns (ok, detail)."""
    exe = exe or find_typst()
    if not exe:
        return False, "typst not found"
    src, pdf = Path(src), Path(pdf)
    tmp = pdf.with_name("." + pdf.stem + ".tmp.pdf")
    try:
        r = subprocess.run([exe, "compile", str(src), str(tmp)], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        _unlink(tmp)
        return False, "typst compile timed out"
    except (OSError, subprocess.SubprocessError) as exc:
        _unlink(tmp)
        return False, "typst compile failed (%s)" % type(exc).__name__
    if r.returncode != 0 or not pdf_complete(tmp):
        _unlink(tmp)
        msg = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return False, "typst compile failed" + (": " + msg[0][:160] if msg else "")
    os.replace(str(tmp), str(pdf))
    return True, "compiled with typst"


def find_latex_engines():
    """``[(engine, path)]`` for the LaTeX engines on PATH, in chain order."""
    if os.environ.get("INDELIBLE_NO_LATEX"):
        return []
    out = []
    for eng in LATEX_ENGINES:
        path = shutil.which(eng)
        if path:
            out.append((eng, path))
    return out


def _is_miktex(exe):
    """MiKTeX installs missing packages on its own unless told not to; TeX Live has no such flag."""
    try:
        r = subprocess.run([exe, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=subprocess.DEVNULL, timeout=15)
        return b"MiKTeX" in (r.stdout or b"")
    except (OSError, subprocess.SubprocessError):
        return False


def latex_command(engine, exe, src, outdir):
    """The command that builds ``src`` into ``outdir``: no shell escape, nothing downloaded
    (tectonic: its local cache only; MiKTeX: its package installer off)."""
    if engine == "tectonic":
        return [exe, "--untrusted", "--only-cached", "--chatter", "minimal", "--outdir", str(outdir), str(src)]
    cmd = [exe, "-interaction=nonstopmode", "-halt-on-error", "-no-shell-escape", "-output-directory=" + str(outdir)]
    if _is_miktex(exe):
        cmd.append("--disable-installer")
    return cmd + [str(src)]


def _latex_error(engine, stdout, stderr, logfile):
    """The first useful line of a failed build, for the notes."""
    text = (stderr or b"").decode("utf-8", "replace") + "\n" + (stdout or b"").decode("utf-8", "replace")
    try:
        text += "\n" + Path(logfile).read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    low = text.lower()
    if engine == "tectonic" and any(m in low for m in TECTONIC_MISSING):
        return LATEX_NOT_CACHED
    for ln in lines:
        if ln.startswith("!") or ln.lower().startswith("error"):
            return ln[:160]
    return lines[0][:160] if lines else ""


def compile_latex(src, pdf, engine, exe, timeout=LATEX_TIMEOUT_S):
    """Build ``src`` with one LaTeX engine in a temp folder, then move the PDF into place.
    xelatex and lualatex run twice (the "page X of Y" footer needs the second pass);
    tectonic reruns on its own. Returns (ok, detail)."""
    src, pdf = Path(src), Path(pdf)
    work = Path(tempfile.mkdtemp(prefix="indelible-tex-"))
    try:
        job = work / "sheet.tex"
        shutil.copyfile(str(src), str(job))
        cmd = latex_command(engine, exe, job, work)
        for _ in range(1 if engine == "tectonic" else 2):
            r = subprocess.run(cmd, cwd=str(work), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, timeout=timeout)
            if r.returncode != 0:
                break
        out = work / "sheet.pdf"
        if r.returncode != 0 or not pdf_complete(out):
            msg = _latex_error(engine, r.stdout, r.stderr, work / "sheet.log")
            return False, "%s failed%s" % (engine, ": " + msg if msg else "")
        os.replace(str(out), str(pdf))
        return True, "compiled with %s" % engine
    except subprocess.TimeoutExpired:
        return False, "%s timed out" % engine
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "%s failed (%s)" % (engine, type(exc).__name__)
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


def _shell_quote(path):
    return '"%s"' % path if any(c.isspace() for c in path) else path


def _which_any(names):
    for n in names:
        if shutil.which(n):
            return n
    return None


def latex_setup(platform=None):
    """What doctor offers when no LaTeX engine works, as data. Nothing here is ever run by
    the scripts: Claude asks the learner, and runs ``install`` only after their yes.

    ``engine``: the engine found (or None). ``install``: a one-line command for this computer's
    package manager, or None (then ``how`` points to the install page). ``warmup``: tectonic
    downloads its packages on its first build, which every sheet build refuses (``-C``), so
    after installing, one build without ``-C`` fetches them; doctor fills in the file to build.
    """
    platform = platform or sys.platform
    engines = find_latex_engines()
    engine = engines[0][0] if engines else None
    install, how = None, "see https://tectonic-typesetting.github.io/en-US/install.html"
    if not engines:
        manager = _which_any(["brew"]) if platform == "darwin" else _which_any(
            ["scoop", "conda", "mamba"] if os.name == "nt" or platform.startswith("win")
            else ["brew", "conda", "mamba", "pacman"])
        install = {"brew": "brew install tectonic", "scoop": "scoop install tectonic",
                   "conda": "conda install -c conda-forge tectonic",
                   "mamba": "mamba install -c conda-forge tectonic",
                   "pacman": "sudo pacman -S tectonic"}.get(manager)
        if install:
            how = "about 30 MB, then a one-time download of the LaTeX packages its sheets use"
    return {"engine": engine, "install": install, "how": how,
            "warmup": "tectonic --untrusted --chatter minimal --outdir {dir} {file}"}


def print_html_to_pdf(html_path, pdf, exe=None, timeout=RENDER_TIMEOUT_S):
    """Chrome/Chromium/Edge headless ``--print-to-pdf``. Returns (ok, detail)."""
    exe = exe or find_chrome()
    if not exe:
        return False, "no Chrome, Chromium or Edge found"
    html_path, pdf = Path(html_path), Path(pdf)
    profile = tempfile.mkdtemp(prefix="indelible-chrome-")
    tmp = pdf.with_name("." + pdf.stem + ".tmp.pdf")
    _unlink(tmp)
    try:
        # --use-mock-keychain / --password-store=basic: never touch the OS keychain
        # (on macOS a headless print otherwise can raise keychain dialogs).
        # BROWSER_OFFLINE_FLAGS: no network traffic at all (see the constant).
        cmd = [exe, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               "--use-mock-keychain", "--password-store=basic",
               "--disable-extensions"] + list(BROWSER_OFFLINE_FLAGS) + [
               "--user-data-dir=" + profile,
               "--no-pdf-header-footer", "--print-to-pdf-no-header",
               "--print-to-pdf=" + str(tmp), html_path.resolve().as_uri()]
        if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
            cmd.insert(1, "--no-sandbox")  # Chromium refuses to run as root without it (containers, CI)
        ok = _run_until_pdf(cmd, tmp, timeout)
        if not ok:
            _unlink(tmp)
            return False, "browser print to PDF failed"
        os.replace(str(tmp), str(pdf))
        return True, "printed with %s" % Path(exe).name
    except (OSError, subprocess.SubprocessError) as exc:
        _unlink(tmp)
        return False, "browser print failed (%s)" % type(exc).__name__
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def _unlink(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


# ==========================================================================
# Backend detection (doctor) and the build chain
# ==========================================================================

SAMPLE_SPEC = {
    "v": 1, "id": "doctor-test", "type": "drills", "subject": "test", "title": "Test sheet",
    "est_min": 1, "tools": "none",
    "items": [{"n": 1, "topic": "T01", "layer": "verbal", "op": "test",
               "text": "Ação · Ñandú · Γειά σου · x² ≤ 3 → √9 = 3",
               "asks": [{"id": "1a", "label": "Answer:", "check": True, "check_hint": "Put it back in."}]}],
    "blocks": [{"title": "Block A", "items": [1]}],
    "terms": [], "theory": None, "least_sure": True,
}


SAMPLE_LATEX_SPEC = {
    "v": 1, "id": "doctor-test", "type": "theory", "subject": "test", "title": "Test sheet: $\\int x^{2}\\,dx$",
    "est_min": 1, "tools": "none",
    "items": [{"n": 1, "topic": "T01", "layer": "procedural", "op": "test",
               "text": "Ação · Ñandú · Γειά σου · x² ≤ 3 → √9 = 3 ✓ `code`\n\n$$\\frac{a}{b} \\qquad \\sum_{i=1}^{n} i$$",
               "asks": [{"id": "1a", "label": "Answer, $x =$", "check": True, "check_hint": "Put $x$ back in."}]}],
    "blocks": [], "terms": [],
    "theory": {"floor": ["$x^{n}$"], "words": [{"term": "$\\mathbb{R}$", "gloss": "", "def": "$\\mathcal{A}$"}],
               "sections": [{"kind": "worked", "title": "$e^{x}$", "body": "| a | $b$ |\n|---|---|\n| $\\tfrac{1}{2}$ | 2 |"},
                            {"kind": "rule", "title": "Rule", "body": "$$\\int_{0}^{1} \\sqrt{x}\\,dx$$"},
                            {"kind": "warning", "title": "Warning", "body": "```\nx = 1\n```"}],
               "pages": None},
    "least_sure": False,
}
# Maths at every size the template uses (and the sizes of their scripts), so one build of the
# sample fetches every font a sheet can need: tectonic downloads only what a build touches.
LATEX_SAMPLE_SIZES = "".join(
    "{\\%s $0123456789+-=()[]|/.,;:!x^{2}_{i}{}^{(3)} \\frac{a}{b} \\int \\sum \\sqrt{x} \\mathbb{R} "
    "\\mathcal{A} \\mathfrak{g} \\boldsymbol{x} \\checkmark \\le \\cdot \\to \\infty \\{\\}$ "
    "$\\displaystyle \\frac{12}{(x+3)} \\int_{0}^{1} \\sum_{i=1}^{n} \\left( \\frac{a}{b} \\right)$ "
    "\\textsuperscript{2}\\textsubscript{2} \\texttt{a} \\textit{a} \\textbf{a}}\\par\n" % size
    for size in ("tiny", "scriptsize", "footnotesize", "small", "normalsize", "large", "Large", "LARGE", "huge"))


def latex_sample_source():
    """The LaTeX source doctor test-compiles and offers as tectonic's one-time warm-up."""
    src = render_latex(SAMPLE_LATEX_SPEC, date="2026-01-01")
    return src.replace("\\label{indelible-last-page}", "{\\boldmath $x$}\\par\n" + LATEX_SAMPLE_SIZES
                       + "\\label{indelible-last-page}", 1)


def _test_backend(name, exe):
    tmp = Path(tempfile.mkdtemp(prefix="indelible-render-test-"))
    try:
        if name in LATEX_ENGINES:
            src = tmp / "test.tex"
            fio.write_text(src, latex_sample_source(), backup=False)
            ok, detail = compile_latex(src, tmp / "test.pdf", name, exe)
            return ok, "test compile passed" if ok else detail
        if name == "typst":
            src = tmp / "test.typ"
            fio.write_text(src, render_typst(SAMPLE_SPEC), backup=False)
            ok, detail = compile_typst(src, tmp / "test.pdf", exe=exe)
            return ok, "test compile passed" if ok else detail
        src = tmp / "test.html"
        fio.write_text(src, render_html(SAMPLE_SPEC), backup=False)
        ok, detail = print_html_to_pdf(src, tmp / "test.pdf", exe=exe)
        return ok, "test print passed" if ok else detail
    except Exception as exc:  # a broken renderer must never break doctor
        return False, "test failed (%s)" % type(exc).__name__
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def detect_backends(quick=False):
    """One row per renderer, in chain order, each ``{"name","found","ok","detail","path"}``.

    ``ok`` comes from a real test compile of the shipped template (LaTeX, typst) or a
    real test print of the shipped HTML template (Chrome/Chromium/Edge). With
    ``quick`` the programs are only looked up. Once one LaTeX engine passes, the
    others are not compiled (the build uses the first that works). ``html`` and
    ``md`` always work.
    """
    rows = []
    found = dict(find_latex_engines())
    latex_ok = False
    for eng in LATEX_ENGINES:
        path = found.get(eng)
        if not path:
            rows.append({"name": eng, "found": False, "ok": False, "detail": "not found", "path": None})
            continue
        if quick:
            ok, detail = True, "found (not test-compiled)"
        elif latex_ok:
            ok, detail = True, "found (not test-compiled: an engine above works)"
        else:
            ok, detail = _test_backend(eng, path)
        latex_ok = latex_ok or ok
        rows.append({"name": eng, "found": True, "ok": ok, "detail": detail, "path": path})
    typst = find_typst()
    if typst:
        ok, detail = (True, "found (not test-compiled)") if quick else _test_backend("typst", typst)
        rows.append({"name": "typst", "found": True, "ok": ok, "detail": detail, "path": typst})
    else:
        rows.append({"name": "typst", "found": False, "ok": False, "detail": "not found", "path": None})
    chrome = find_chrome()
    if chrome:
        ok, detail = (True, "found (not test-printed)") if quick else _test_backend("chrome", chrome)
        rows.append({"name": "chrome", "found": True, "ok": ok, "detail": detail, "path": chrome})
    else:
        rows.append({"name": "chrome", "found": False, "ok": False,
                     "detail": "no Chrome, Chromium or Edge found", "path": None})
    rows.append({"name": "html", "found": True, "ok": True,
                 "detail": "always available (open it in a browser and print)", "path": None})
    rows.append({"name": "md", "found": True, "ok": True, "detail": "always available (on screen)", "path": None})
    return rows


def backend_name(row_name):
    """A detect_backends row -> the backend it serves: each LaTeX engine serves ``latex``."""
    return "latex" if row_name in LATEX_ENGINES else row_name


def working_backends(quick=False):
    """Names of the backends that work here, in chain order."""
    out = []
    for r in detect_backends(quick=quick):
        name = backend_name(r["name"])
        if r.get("ok") and name in BACKENDS and name not in out:
            out.append(name)
    return out


def backend_order(fmt=None, preferred=None):
    """The backends to try, in order, for a requested format."""
    if fmt == "md":
        return ["md"]
    if fmt == "html":
        return ["html"]
    chain = list(BACKENDS)
    if fmt == "pdf":
        return chain
    if preferred in BACKENDS:
        chain.remove(preferred)
        chain.insert(0, preferred)
    return chain


def render_sheet(spec, out_dir, base, fmt=None, preferred=None, date=None, tools=None, lang="en", profile=None,
                 reference_sheet=False, sheet_code=None, answer_form=None):
    """Render through the chain. Returns ``{"backend", "files", "notes"}``.

    ``files`` lists the printable output first, then its kept source
    (``.tex``, ``.typ`` or ``.html``) when the output is a PDF.
    """
    if fmt not in (None,) + FORMATS:
        from lib import UsageError
        raise UsageError("--format must be pdf, html or md")
    out_dir = Path(out_dir)
    fio.ensure_dir(out_dir)
    notes = []
    kw = {"date": date, "tools": tools, "lang": lang, "profile": profile, "reference_sheet": reference_sheet,
          "sheet_code": sheet_code, "answer_form": answer_form}
    for b in backend_order(fmt, preferred):
        if b == "latex":
            engines = find_latex_engines()
            if not engines:
                notes.append("no LaTeX engine found")
                continue
            src, pdf = out_dir / (base + ".tex"), out_dir / (base + ".pdf")
            fio.write_text(src, render_latex(spec, **kw), backup=False)
            missing = None
            for eng, exe in engines:
                ok, detail = compile_latex(src, pdf, eng, exe)
                if ok:
                    return {"backend": "latex", "files": [pdf, src], "notes": notes}
                if eng == "tectonic" and LATEX_NOT_CACHED in detail:
                    missing = exe
                    detail = ("tectonic lacks LaTeX files this sheet needs (a one-time download). With the "
                              "learner's yes run: %s, then build again"
                              % latex_setup()["warmup"].replace("tectonic", _shell_quote(exe), 1).format(
                                  dir=_shell_quote(str(out_dir)), file=_shell_quote(str(src))))
                notes.append(detail)
            if missing is None:
                _unlink(src)   # kept when tectonic only lacks files: the note's command builds it
        elif b == "typst":
            exe = find_typst()
            if not exe:
                notes.append("typst not found")
                continue
            src, pdf = out_dir / (base + ".typ"), out_dir / (base + ".pdf")
            fio.write_text(src, render_typst(spec, **kw), backup=False)
            ok, detail = compile_typst(src, pdf, exe=exe)
            if ok:
                return {"backend": "typst", "files": [pdf, src], "notes": notes}
            _unlink(src)
            notes.append(detail)
        elif b == "chrome":
            exe = find_chrome()
            if not exe:
                notes.append("no Chrome, Chromium or Edge found")
                continue
            src, pdf = out_dir / (base + ".html"), out_dir / (base + ".pdf")
            fio.write_text(src, render_html(spec, **kw), backup=False)
            ok, detail = print_html_to_pdf(src, pdf, exe=exe)
            if ok:
                return {"backend": "chrome", "files": [pdf, src], "notes": notes}
            notes.append(detail)
        elif b == "html":
            out = out_dir / (base + ".html")
            fio.write_text(out, render_html(spec, **kw), backup=False)
            return {"backend": "html", "files": [out], "notes": notes}
        elif b == "md":
            out = out_dir / (base + ".md")
            fio.write_text(out, render_markdown(spec, **kw), backup=False)
            return {"backend": "md", "files": [out], "notes": notes}
    from lib import CheckFailed
    raise CheckFailed("No renderer worked: " + "; ".join(notes))
