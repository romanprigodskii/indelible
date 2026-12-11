"""LaTeX sheets (v0.1.8): maths markup, its Unicode reading, tables, the LaTeX renderer,
the engine chain, lint L15 and doctor's offer to install or warm up tectonic.

A real build runs only where tectonic, xelatex or lualatex can compile offline; the rest
needs no TeX at all.
"""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from helpers import make_ws, run
    from test_sheet import NOW, answers_for, drills_spec, theory_spec
    from test_lint import result
except ImportError:  # run as part of the tests package
    from tests.helpers import make_ws, run
    from tests.test_sheet import NOW, answers_for, drills_spec, theory_spec
    from tests.test_lint import result

from lib import lint, render
from lib import io as fio

DAY = "2026-10-15"


def maths_theory(**over):
    """A theory sheet written the way builder rule 14 asks: $...$, a boxed $$...$$, a table."""
    spec = theory_spec(**over)
    spec["title"] = "Integrals of $e^{x}$ and $\\tfrac{1}{x}$"
    spec["theory"]["sections"][0]["body"] = (
        "$(e^{x})' = e^{x}$, so:\n\n$$\\int e^{x}\\,dx = e^{x} + C \\qquad \\int \\frac{7}{x}\\,dx = 7\\ln x + C$$\n\n"
        "| integrand | rewritten | answer |\n|---|---|---|\n| $\\dfrac{1}{x^{4}}$ | $x^{-4}$ | $-\\dfrac{1}{3x^{3}} + C$ |\n\n"
        "Check: $(7\\ln x)' = \\tfrac{7}{x}$ ✓")
    return spec


class MathMarkup(unittest.TestCase):
    def test_spans_follow_the_dollar_rules(self):
        self.assertEqual(render.split_math("so $x^2$ and $$\\int f$$ end"),
                         [("text", "so "), ("math", "x^2"), ("text", " and "), ("display", "\\int f"), ("text", " end")])
        for money in ("It costs $5 and $10.", "Pay $ 3 or $4", "Title with $dollar and #hash"):
            self.assertEqual([k for k, _ in render.split_math(money)], ["text"], money)
        self.assertEqual(render.split_math("a literal \\$x\\$ here"), [("text", "a literal $x$ here")])

    def test_no_maths_inside_code(self):
        self.assertEqual(render.inline_parts("run `echo $HOME$` then $y$"),
                         [("text", "run "), ("code", "echo $HOME$"), ("text", " then "), ("math", "y")])
        self.assertFalse(render.has_math("```\nprice = $a$\n```"))
        self.assertTrue(render.has_math("| $x$ | b |"))

    def test_unicode_reading(self):
        cases = {
            "\\int \\frac{1}{x^{4}}\\,dx = \\frac{x^{-3}}{-3} + C": "∫ 1/x⁴ dx = x⁻³/(−3) + C",
            "-\\dfrac{1}{3x^{3}}": "−1/(3x³)",
            "\\sqrt[3]{x} + \\sqrt{x+1}": "∛x + √(x+1)",
            "\\int_0^2 e^{x}\\,dx": "∫₀² eˣ dx",
            "\\left(-\\tfrac13 x^{-3}\\right)'": "(−1/3 x⁻³)′",
            "x^{4/3}": "x^(4/3)",
            "\\bar{x} \\le \\mu \\cdot 2": "x̄ ≤ μ · 2",
            "\\text{if } x \\in \\mathbb{R}": "if x ∈ ℝ",
            "\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}": "(1 2; 3 4)",
        }
        for src, want in cases.items():
            self.assertEqual(re.sub(r"\s+", " ", render.math_text(src)), want, src)

    def test_plain_text_keeps_code_and_reads_maths(self):
        self.assertEqual(render.plain_text("Use `x$1$` for $x^{2}$\n```\n$a$\n```"), "Use `x$1$` for x²\n```\n$a$\n```")

    def test_unsafe_maths_is_refused(self):
        for src in ("\\input{/etc/passwd}", "\\def\\x{1}", "x^^5c", "\\csname foo\\endcsname", "{x",
                    "x}", "\\begin{verbatim}x\\end{verbatim}", "\\begin{cases} x", "\\makeatletter",
                    "\\write18{ls}", "\\immediate\\openout"):
            self.assertIsNotNone(render.math_problem(src), src)
        for src in ("\\frac{a}{b}", "\\begin{cases} x & 1 \\\\ y & 2 \\end{cases}", "\\{x\\}", "\\text{a}"):
            self.assertIsNone(render.math_problem(src), src)


class Tables(unittest.TestCase):
    def test_a_pipe_paragraph_is_a_table(self):
        blk = render.segments("| a | $|x|$ | b \\| c |\n|---|---|---|\n| 1 | 2 |")[0]
        self.assertEqual(blk, {"kind": "table", "header": True, "rows": [["a", "$|x|$", "b | c"], ["1", "2", ""]]})
        self.assertEqual(render.segments("| one line, no header |")[0]["header"], False)
        self.assertEqual(render.segments("| a\nb |")[0]["kind"], "p")

    def test_every_format_prints_the_table(self):
        spec = maths_theory()
        self.assertIn('<table class="info">', render.render_html(spec, date=DAY))
        self.assertIn("| integrand | rewritten | answer |", render.render_markdown(spec, date=DAY))
        self.assertIn("table(columns: 3", render.render_typst(spec, date=DAY))
        self.assertIn("\\begin{tabular}{l|l|l}", render.render_latex(spec, date=DAY))


class LatexRender(unittest.TestCase):
    def test_learner_text_is_escaped(self):
        spec = drills_spec()
        spec["items"][0]["text"] = "Costs #1 = $5 & 50% off_now {x} ~y^z back\\slash -- [draft]\nline two"
        src = render.render_latex(spec, date=DAY)
        self.assertIn("Costs \\#1 = \\$5 \\& 50\\% off\\_now \\{x\\} \\textasciitilde{}y\\textasciicircum{}z "
                      "back\\textbackslash{}slash -{}- [draft]\\\\\\relax\nline two", src)
        self.assertNotRegex(src, r"(?<!\\)\$[a-z_]+", "the template placeholder is filled")

    def test_maths_is_typeset_and_displays_are_boxed_in_theory(self):
        src = render.render_latex(maths_theory(), date=DAY)
        self.assertIn("{\\LARGE\\bfseries Integrals of $e^{x}$ and $\\tfrac{1}{x}$}", src)
        self.assertIn("\\begin{nbox}\n\\[ \\int e^{x}\\,dx = e^{x} + C \\qquad \\int \\frac{7}{x}\\,dx = 7\\ln x + C \\]\n\\end{nbox}", src)
        self.assertIn("$-\\dfrac{1}{3x^{3}} + C$", src)
        self.assertIn("\\sect{1\\quad A worked case}", src)

    def test_unsafe_maths_prints_as_text(self):
        spec = drills_spec()
        spec["items"][0]["text"] = "Read $\\input{/etc/passwd}$ now"
        src = render.render_latex(spec, date=DAY)
        self.assertNotIn("\\input{/etc", src)
        self.assertIn("Read input/etc/passwd now", src)

    def test_the_sheet_carries_what_every_sheet_carries(self):
        src = render.render_latex(drills_spec(), date=DAY, sheet_code="IELTS-07")
        for part in ("\\textbf{Rules}", "Start time:", "\\answerbox{", "\\checkline", "\\begin{gatebox}",
                     "Stop time:", "Least sure I chose the right idea (item numbers):", "Sheet IELTS-07",
                     "Thursday 15 October 2026", "\\label{indelible-last-page}", "page \\thepage\\ of"):
            self.assertIn(part, src)
        self.assertIn("Date:\\ \\fillin{3.5cm}", render.render_latex(drills_spec(), date=False))

    def test_other_formats_read_the_maths(self):
        spec = maths_theory()
        html = render.render_html(spec, date=DAY)
        self.assertIn('<span class="math display">∫ eˣ dx = eˣ + C', html)
        self.assertIn("<title>Integrals of eˣ and 1/x · ", html)
        md = render.render_markdown(spec, date=DAY)
        self.assertIn("# Integrals of $e^{x}$ and $\\tfrac{1}{x}$", md)
        self.assertIn('#align(center, "∫ eˣ dx', render.render_typst(spec, date=DAY))

    def test_the_template_has_one_placeholder(self):
        text = (render.TEMPLATES_DIR / "tex" / "sheet.tex").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\$\w*", text), ["$body"], "string.Template reads every $")


class LatexChain(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="indelible-latex-"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_commands_never_download_or_escape(self):
        cmd = render.latex_command("tectonic", "/bin/tectonic", "s.tex", "/o")
        self.assertIn("--only-cached", cmd)
        self.assertIn("--untrusted", cmd)
        with mock.patch.object(render, "_is_miktex", return_value=True):
            cmd = render.latex_command("xelatex", "/bin/xelatex", "s.tex", "/o")
        self.assertIn("-no-shell-escape", cmd)
        self.assertIn("--disable-installer", cmd)

    def test_latex_comes_first_and_falls_back(self):
        with mock.patch.object(render, "find_latex_engines", return_value=[("tectonic", "/nonexistent/tectonic")]), \
                mock.patch.object(render, "find_typst", return_value=None), \
                mock.patch.object(render, "find_chrome", return_value=None):
            res = render.render_sheet(drills_spec(), self.tmp, "x", fmt=None, date=DAY)
        self.assertEqual(res["backend"], "html")
        self.assertTrue(any(n.startswith("tectonic failed") for n in res["notes"]), res["notes"])
        self.assertFalse((self.tmp / "x.tex").exists(), "a failed LaTeX source is not left behind")

    def test_a_working_engine_records_latex(self):
        from lib import cmd_setup
        rows = [{"name": "tectonic", "ok": True}, {"name": "chrome", "ok": True}]
        self.assertEqual(cmd_setup.first_working_backend(rows), "latex")
        self.assertIsNone(cmd_setup.latex_offer(rows))

    def test_doctor_offers_an_install_or_a_warmup(self):
        from lib import cmd_setup
        rows = [{"name": "tectonic", "found": False, "ok": False}, {"name": "html", "ok": True}]
        with mock.patch.object(render, "_which_any", return_value="brew"):
            offer = cmd_setup.latex_offer(rows, quick=True)
        self.assertEqual((offer["step"], offer["install"]), ("install", "brew install tectonic"))
        with mock.patch.object(render, "_which_any", return_value=None):
            offer = cmd_setup.latex_offer(rows, quick=True)
        self.assertIsNone(offer["install"])
        self.assertIn("tectonic-typesetting.github.io", offer["how"])
        ws = make_ws(self.tmp, "A")
        from lib import ws as wsmod
        rows = [{"name": "tectonic", "found": True, "ok": False, "path": "/opt/tex/tectonic"}]
        offer = cmd_setup.latex_offer(rows, ws=wsmod.Workspace(ws))
        self.assertEqual(offer["step"], "warmup")
        sample = ws / ".indelible" / "latex-warmup.tex"
        self.assertTrue(sample.is_file())
        self.assertIn("/opt/tex/tectonic --untrusted", offer["warmup"])
        self.assertNotIn("--only-cached", offer["warmup"], "the warm-up is the one build that downloads")
        self.assertIn(str(sample), offer["warmup"])

    def test_doctor_json_carries_the_offer(self):
        ws = make_ws(self.tmp, "A")
        r = run(["doctor", "--quick", "--json"], ws=ws, now=NOW)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["latex"]["step"], "install")
        r = run(["doctor", "--quick"], ws=ws, now=NOW)
        self.assertIn("  LaTeX       none", r.stdout)

    @unittest.skipUnless(shutil.which("tectonic") or shutil.which("xelatex") or shutil.which("lualatex"),
                         "no LaTeX engine on PATH")
    def test_a_real_build(self):
        with mock.patch.dict(os.environ, {"INDELIBLE_NO_LATEX": ""}):
            engines = render.find_latex_engines()
        eng, exe = engines[0]
        src = self.tmp / "s.tex"
        for name, spec in (("drills", drills_spec()), ("theory", maths_theory())):
            fio.write_text(src, render.render_latex(spec, date=DAY), backup=False)
            ok, detail = render.compile_latex(src, self.tmp / (name + ".pdf"), eng, exe)
            if not ok and "not downloaded" in detail:
                self.skipTest("tectonic has not fetched its packages here")
            self.assertTrue(ok, detail)
            self.assertTrue(render.pdf_complete(self.tmp / (name + ".pdf")))


class LintL15(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("INDELIBLE_NOW")
        os.environ["INDELIBLE_NOW"] = NOW

    def tearDown(self):
        if self._old is None:
            os.environ.pop("INDELIBLE_NOW", None)
        else:
            os.environ["INDELIBLE_NOW"] = self._old

    def test_good_maths_passes(self):
        r = result(maths_theory(), "L15")
        self.assertEqual(r["status"], "PASS")
        self.assertIn("safe to typeset", r["detail"])
        self.assertEqual(result(drills_spec(), "L15")["detail"], "no maths")

    def test_bad_maths_fails_with_where(self):
        spec = drills_spec()
        spec["items"][0]["text"] = "Find $\\input{x}$ here"
        spec["items"][1]["text"] = "Open $$\\int x"
        spec["items"][2]["text"] = "Old style \\(x^2\\)"
        r = result(spec, "L15")
        self.assertEqual(r["status"], "FAIL")
        self.assertIn("item 1: \\input is not allowed in maths", r["detail"])
        self.assertIn("item 2: a $$ with no closing $$", r["detail"])
        self.assertIn("item 3: maths in \\( \\) or \\[ \\] prints as text", r["detail"])

    def test_key_leak_reads_maths_as_seen(self):
        spec = drills_spec()
        spec["items"][0]["text"] = "Simplify to $2x^{3}$ please"
        key = answers_for(spec)
        key[spec["items"][0]["asks"][0]["id"]]["accept"] = ["2x³"]
        self.assertEqual(result(spec, "L8", key=key)["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
