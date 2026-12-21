#!/usr/bin/env python3
"""Render _data/*.yml into an Awesome-CV LaTeX document and compile it.

  python3 tools/build_cv.py              # public CV -> assets/cv.pdf
  python3 tools/build_cv.py --lang es            # Spanish -> build/cv_es.pdf
  python3 tools/build_cv.py --lang es --simple   # two pages -> build/simple_cv_es.pdf
  python3 tools/build_cv.py --simple -o ~/cv.pdf # write it wherever you like
  python3 tools/build_cv.py --private    # adds home address and phone number
  python3 tools/build_cv.py --no-pdf     # stop after writing cv/cv.tex
  python3 tools/build_cv.py --no-publications
  python3 tools/build_cv.py --publist    # stand-alone publication list PDF

The PDF lands at assets/cv.pdf, which is what `links.cv` in _config.yml points at,
so the website always serves the CV built from the same data it renders itself.
Every other variant goes to build/ (gitignored) unless -o says otherwise.

Translations are the `<field>_<lang>` entries next to each field in _data/*.yml,
plus the headings in _data/i18n.yml. Untranslated fields print in English and are
listed at the end. Thesis, talk and paper titles stay as they were published.

That file is published, so by default it carries no home address or phone number;
the header falls back to the institution. Pass --private to merge in
_data/private.yml (gitignored) and write cv-private.pdf instead, for applications.
"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import re
import shutil
import subprocess
import sys

import jinja2
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
CVDIR = ROOT / "cv"

# Order matters: these become the \cvsection headings, in this sequence.
TALK_SECTIONS = ["conferences", "schools"]


def _escape(text: str) -> str:
    """Escape LaTeX specials. Backslash first, or we escape our own escapes."""
    out = text.replace("\\", r"\textbackslash{}")
    for char in ("&", "%", "$", "#", "_"):
        out = out.replace(char, "\\" + char)
    return out.replace("~", r"\textasciitilde{}").replace("^", r"\textasciicircum{}")


# INSPIRE titles carry real LaTeX in both common spellings: "$\\pi^+$-Ar" and
# "\\(\\nu\\) cross-section". Escaping $, ^ or the backslash would print the markup
# instead of the symbol, so these spans are passed through untouched.
MATH_RE = re.compile(r"\$[^$]*\$|\\\(.*?\\\)")


def tex(text: object) -> str:
    """Escape LaTeX specials, leaving inline math from INSPIRE intact."""
    if text is None:
        return ""
    s = str(text)
    out, last = [], 0
    for m in MATH_RE.finditer(s):
        out.append(_escape(s[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(_escape(s[last:]))
    return "".join(out)


def md(text: object) -> str:
    """Escape, then re-expand the small Markdown subset the YAML uses.

    Supported: **bold** and [label](url). The \\LaTeX logo macro is deliberately
    not substituted -- its kerning collapses in awesome-cv's sans-serif skill rows,
    so the plain word reads better.
    """
    out = tex(text)
    out = re.sub(r"\*\*(.+?)\*\*", r"\\textbf{\1}", out)
    out = re.sub(r"\[(.+?)\]\((.+?)\)", r"\\href{\2}{\1}", out)
    return out


def authors(pub: dict) -> str:
    """Author line, with your own name bolded and a trailing italic et al."""
    rendered = []
    for name in pub["authors"]:
        escaped = tex(name)
        if "Manthey" in name:
            escaped = r"\textbf{" + escaped + "}"
        rendered.append(escaped)
    line = "; ".join(rendered)
    line += r" \emph{et al.}" if pub.get("et_al") else ""
    if pub.get("corresponding"):
        # Name yourself only when the author line does not already do so
        # (collaboration papers print just "DUNE Collaboration").
        if any("Manthey" in name for name in pub["authors"]):
            line += " (corresponding author)"
        else:
            line += r" (\textbf{S. Manthey Corchado}, corresponding author)"
    return line


def venue(pub: dict) -> str:
    """The journal/volume/pages tail after a title, or 'in preparation'."""
    if not pub.get("journal"):
        return r", \emph{preprint}" + (f", {pub['year']}" if pub.get("year") else "")
    bits = [r", \emph{" + tex(pub["journal"]) + "}"]
    if pub.get("volume"):
        bits.append(f" {tex(pub['volume'])}")
    if pub.get("number"):
        bits.append(f"({tex(pub['number'])})")
    if pub.get("pages"):
        bits.append(f", {tex(pub['pages'])}")
    if pub.get("year"):
        bits.append(f", {pub['year']}")
    return "".join(bits) + "."


def publink(pub: dict) -> str:
    """Prefer a DOI, fall back to arXiv, then to the INSPIRE record."""
    if pub.get("doi"):
        return rf"\href{{https://doi.org/{pub['doi']}}}{{doi:{tex(pub['doi'])}}}"
    if pub.get("arxiv"):
        return rf"\href{{https://arxiv.org/abs/{pub['arxiv']}}}{{arXiv:{pub['arxiv']}}}"
    return rf"\href{{https://inspirehep.net/literature/{pub['recid']}}}{{INSPIRE}}"


def load(name: str) -> object:
    path = ROOT / "_data" / f"{name}.yml"
    if not path.exists():
        return None
    return yaml.safe_load(path.read_text())


# Fields that need a `<field>_<lang>` entry, per data file. The rest either stay
# in the original language (titles) or go through the i18n `replace` table.
TRANSLATED = {
    "profile": {"position", "subtitle"},
    "education": {"degree", "status"},
    "experience": {"responsibilities", "title", "highlights", "summary"},
    "skills": {"category", "detail", "name"},
    "research": {"label", "paragraphs"},
}
PLACES_AND_DATES = {"location", "dates", "graduated"}


def localize(node: object, lang: str, replace: list, wanted: set,
             missing: list, where: str) -> object:
    """Swap each `<field>` for its `<field>_<lang>`, recording what has none."""
    if isinstance(node, list):
        return [localize(n, lang, replace, wanted, missing, f"{where}[{i}]")
                for i, n in enumerate(node)]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        translated = node.get(f"{key}_{lang}")
        if translated is not None:
            out[key] = translated
            continue
        if key in wanted and value:
            missing.append(f"{where}.{key}")
        if key in PLACES_AND_DATES and isinstance(value, str):
            for old, new in replace:
                value = value.replace(old, new)
        out[key] = localize(value, lang, replace, wanted, missing, f"{where}.{key}")
    return out


def long_date(day: datetime.date, lang: str, replace: list) -> str:
    """The footer date. English keeps LaTeX's own \\today."""
    if lang == "en":
        return r"\today"
    months = dict(replace)
    month = months.get(day.strftime("%B"), day.strftime("%B"))
    if lang == "es":
        return f"{day.day} de {month} de {day.year}"
    return f"{day.day} {month} {day.year}"


def main() -> int:
    i18n = load("i18n")
    codes = [entry["code"] for entry in i18n["languages"]]

    ap = argparse.ArgumentParser(
        description="Build a CV PDF from _data/*.yml.")
    ap.add_argument("--lang", choices=codes, default="en",
                    help="language of the CV (default: en)")
    ap.add_argument("--simple", action="store_true",
                    help="short CV: leave out the Research Activities section, "
                         "which is everything after page two")
    ap.add_argument("-o", "--output", type=pathlib.Path, metavar="PDF",
                    help="where to write the PDF")
    ap.add_argument("--no-pdf", action="store_true", help="write cv/cv.tex only")
    ap.add_argument("--private", action="store_true",
                    help="merge _data/private.yml (address, phone) and write "
                         "cv-private.pdf instead of assets/cv.pdf")
    ap.add_argument("--no-publications", action="store_true",
                    help="omit the INSPIRE publication section")
    ap.add_argument("--publist", action="store_true",
                    help="build the stand-alone publication list "
                         "(assets/publications.pdf) instead of the CV")
    args = ap.parse_args()
    if args.publist and (args.simple or args.lang != "en"):
        ap.error("--publist cannot be combined with --lang or --simple")
    if args.output:
        args.output = args.output.expanduser().resolve()
        if args.private and (ROOT / "assets") in args.output.parents:
            ap.error("--private must not write into assets/, which is published")

    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(CVDIR / "templates"),
        # LaTeX uses {} and % heavily, so move Jinja out of the way entirely.
        block_start_string="<%", block_end_string="%>",
        variable_start_string="<<", variable_end_string=">>",
        comment_start_string="<#", comment_end_string="#>",
        trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True,
        undefined=jinja2.StrictUndefined,
    )
    env.filters.update(tex=tex, md=md, authors=authors, venue=venue, publink=publink)

    replace = i18n["replace"].get(args.lang, [])
    missing: list[str] = []

    def data(name: str) -> object:
        raw = load(name)
        if args.lang == "en":
            return raw
        return localize(raw, args.lang, replace, TRANSLATED.get(name, set()),
                        missing, name)

    label = {key: text.get(args.lang) or text["en"]
             for key, text in i18n["strings"].items()}

    talks = data("talks") or []
    for t in talks:
        t["kind"] = label.get(t["kind"], t["kind"])
    talk_sections = [
        (label[key], [t for t in talks if t.get("section") == key])
        for key in TALK_SECTIONS
    ]
    talk_sections = [(h, g) for h, g in talk_sections if g]

    profile = data("profile")
    if args.private:
        private = load("private")
        if not private:
            print("error: --private needs _data/private.yml "
                  "(copy _data/private.example.yml)", file=sys.stderr)
            return 1
        profile = {**profile, **private}

    pubs = None if args.no_publications else load("publications")
    if pubs is None and not args.no_publications:
        print("note: _data/publications.yml missing -- run tools/fetch_inspire.py first")

    template = "publications" if args.publist else "cv"
    name = ("simple_" if args.simple else "") + template
    if args.lang != "en":
        name += f"_{args.lang}"
    rendered = env.get_template(f"{template}.tex.j2").render(
        lang=args.lang,
        label=label,
        today=long_date(datetime.date.today(), args.lang, replace),
        profile=profile,
        education=data("education"),
        experience=data("experience"),
        skills=data("skills"),
        research=None if args.simple else data("research"),
        talk_sections=talk_sections,
        publications=pubs,
    )

    tex_path = CVDIR / f"{name}.tex"
    tex_path.write_text(rendered)
    print(f"wrote {tex_path.relative_to(ROOT)}")
    if missing:
        print(f"note: no {args.lang} translation, printed in English:")
        for field in missing:
            print(f"  {field}")
    if args.no_pdf:
        return 0

    if shutil.which("xelatex") is None:
        print("error: xelatex not found on PATH", file=sys.stderr)
        return 1

    # Twice, so the footer page numbers settle.
    for run in (1, 2):
        proc = subprocess.run(
            ["xelatex", "-interaction=nonstopmode", "-halt-on-error", f"{name}.tex"],
            cwd=CVDIR, capture_output=True, text=True,
        )
        if proc.returncode != 0:
            sys.stderr.write(proc.stdout[-4000:])
            print(f"error: xelatex failed on run {run}", file=sys.stderr)
            return 1

    # The private build never lands in assets/ -- that directory is published.
    if args.output:
        dest = args.output
    elif args.private:
        dest = ROOT / f"{name}-private.pdf"
    elif name == template:
        dest = ROOT / "assets" / f"{name}.pdf"
    else:
        dest = ROOT / "build" / f"{name}.pdf"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(CVDIR / f"{name}.pdf", dest)
    print(f"wrote {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
