"""Offline release checks. All test fixtures live outside the package."""

import sys

sys.dont_write_bytecode = True
import py_compile
from unittest.mock import patch
from common import *

sys.path.insert(0, str(ROOT / "examples"))
from run_minimal_demo import Demo

ALLOWED_EXTS = {".md", ".py", ".json", ".yaml", ".yml", ".csv", ".bib", ".txt", ".tex"}
HARNESS_CORE_FILES = (
    "__init__.py",
    "bootstrap_skeleton.py",
    "bounded_io.py",
    "common_schema.py",
    "error_accumulator.py",
    "skill_runner.py",
)


def estimate(s):
    return sum(2 if ord(x) > 127 else 0 for x in s) + math.ceil(
        sum(ord(x) < 128 for x in s) / 3
    )


def package(root, strict=False, scratch=None):
    paths = list(root.rglob("*"))
    url = root / "GITHUB_URL.txt"
    require(
        not any(
            p.is_symlink() or p.name in (".git", "__pycache__", ".DS_Store") or p.suffix == ".pyc"
            for p in paths
        ),
        "links/cache",
    )
    files = [p for p in paths if p.is_file()]
    require(len(files) <= 50 and len(files) == 42 + int(url.is_file()), f"file count {len(files)}")
    require((root / "scripts/skill_runner.py").is_file(), "missing skill_runner.py")
    for hname in HARNESS_CORE_FILES:
        require((root / "scripts/harness_core" / hname).is_file(), "missing harness_core/" + hname)

    size = 0
    forbidden = ["/Us" + "ers/", "/ho" + "me/", "C:" + chr(92)]
    for p in files:
        require(
            p.name == "LICENSE"
            or p == url
            or p.suffix in ALLOWED_EXTS,
            "extension " + p.name,
        )
        b = p.read_bytes()
        s = b.decode("utf8")
        size += len(b)
        require(
            len(b) <= 500000
            and "\0" not in s
            and not any(x in s for x in forbidden)
            and not re.search(
                r'(?i)(?:api[_-]?key|access[_-]?token|password)\s*[:=]\s*["\x27]?[a-z0-9_-]{10,}|gh[pousr]_[a-zA-Z0-9]{20,}|sk-[a-zA-Z0-9_-]{20,}|-{5}BEGIN .*PRIVATE KEY|[\w.-]+@[\w.-]+\.[a-z]{2,}',
                s,
            ),
            "sensitive or invalid " + p.name,
        )
        if p.suffix in (".json", ".yaml", ".yml"):
            json.loads(s)
        if p.suffix == ".py" and scratch:
            py_compile.compile(
                str(p), cfile=str(scratch / (p.stem + ".pyc")), doraise=True
            )
    require(size <= 2000000, "size")
    skill = (root / "SKILL.md").read_text(encoding="utf-8")
    sub = (root / "SUBMISSION.md").read_text(encoding="utf-8")
    require(
        len(skill.splitlines()) <= 200
        and len(skill.encode("utf-8")) <= 6800
        and "skill_runner.py" in skill,
        f"skill {len(skill.encode('utf-8'))}B/{len(skill.splitlines())}L",
    )
    require(
        50 <= len(sub.splitlines()) <= 70
        and re.findall("^## (.*)$", sub, re.M) == ["好任务", "好作品", "好效果"],
        "submission",
    )
    require(
        load(root / "examples/sample_outputs/expected_result_example.json")[
            "_example_notice"
        ]
        == "ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY",
        "notice",
    )
    if strict or url.is_file():
        require(url.is_file(), "missing GITHUB_URL.txt")
        ls = url.read_text().strip().splitlines()
        require(
            1 <= len(ls) <= 2
            and re.fullmatch(
                r"https://github\.com/[A-Za-z0-9-]+/[\w.-]+(?:/[\w.%/+~-]*)?", ls[0]
            )
            and not re.search(
                r"placeholder|your[-_]?name|example/|/\.{1,2}(?:/|$)", ls[0], re.I
            ),
            "invalid GITHUB_URL.txt",
        )
        if len(ls) == 2:
            require((root / safe(ls[1])).exists(), "missing URL target")
    return dict(
        files=len(files),
        bytes=size,
        skill_bytes=len(skill.encode("utf-8")),
        skill_lines=len(skill.splitlines()),
        skill_estimate=estimate(skill),
    )


def sheet(path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "xl/styles.xml",
            '<styleSheet><numFmts><numFmt numFmtId="170" formatCode="[Red]0"/></numFmts><cellXfs><xf numFmtId="170"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><sheetData><row><c><v>42</v></c><c s="1" t="str"><v>123</v></c><c s="1" t="e"><v>Na</v></c><c t="s"><v/></c><c s="1"><v>45000</v></c></row></sheetData></worksheet>',
        )
    write(path, buf.getvalue())
    require(
        next(xlsx(path))[0] == ["42", "123", "Na", "", "2023-03-15"], "sheet styles"
    )


def pdf_probe(path):
    stream = b"BT /F1 12 Tf 10 20 Td (A synthetic readable page for analysis) Tj ET"
    for chained in (False, True):
        data = base64.a85encode(zlib.compress(stream) if chained else stream) + b"~>"
        filters = b"[/ASCII85Decode /FlateDecode]" if chained else b"/A85"
        write(
            path,
            b"%PDF-1.4\n1 0 obj << /Type /Page /Contents 2 0 R >> endobj\n2 0 obj << /Filter "
            + filters
            + b" >> stream\n"
            + data
            + b"\nendstream\nendobj\n%%EOF"
            + b" " * 1500,
        )
        require("readable" in str(extract_pdf(path, True)["pages"]), "ASCII85")
    write(path, b"%PDF-1.4\n/Encrypt 3 0 R\n%%EOF")
    with patch(
        "subprocess.run",
        side_effect=[
            subprocess.CompletedProcess(
                [], 0, stdout=b"usable text across an encrypted page (cid:12)"
            )
        ]
        + [OSError()] * 4,
    ):
        pdf = extract_pdf(path)
        require(
            pdf["encrypted"]
            and len(pdf["attempts"]) == 5
            and "partial_glyph_loss" in pdf["issues"]
            and pdf["status"] == "ok",
            "empty password fallback",
        )
    require(extract_pdf(path, True)["status"] == "corrupt_or_encrypted", "encrypted")
    write(path, b"%PDF-1.4\n/Subtype /Image\n%%EOF")
    require(extract_pdf(path, True)["status"] == "unextractable_scan_layer", "scan")


def probes(t):
    sheet(t / "table.xlsx")
    pdf_probe(t / "probe.pdf")
    link = t / "alias"
    link.symlink_to(t, target_is_directory=True)
    demo = Demo(link / "inner", True)
    private = demo.i / "private"
    private.mkdir()
    file = demo.i / "blocked"
    write(file, "hidden")
    try:
        for x in (private, file):
            os.chmod(x, 0)
        demo.prepare()
        demo.delta()
        v = inventory(demo.w.resolve())
        require(
            {x["code"] for x in v["issues"]}
            == {"directory_unreadable", "file_unreadable"},
            "permissions",
        )
        require(
            len(v["records"]) == 10 and "bdsk-url-1" in v["records"][8]["raw"],
            "bib/task",
        )
        require(not list(demo.w.rglob("*.jsonl")) and not list(demo.o.rglob("*.jsonl")), "jsonl output forbidden")
        pieces = lines(chunks_file(demo.w))
        require(
            any(
                chr(96) * 3 in x["text"] and quote_in_text("incremental", x["text"])
                for x in pieces
            ),
            "fences",
        )
        require(
            any("Reference trap" in x["text"] and x["in_references"] for x in pieces)
            and any(
                "Appendix A" in x["text"] and not x["in_references"] for x in pieces
            ),
            "references",
        )
        require(
            all(
                stat.S_IMODE(p.stat().st_mode) == 0o644
                for p in demo.w.rglob("*")
                if p.is_file()
            ),
            "output mode",
        )
    finally:
        os.chmod(private, 0o755)
        os.chmod(file, 0o644)


def main():
    ap = BatchParser()
    ap.add_argument("--strict-github", action="store_true")
    ap.add_argument("--stdlib-only", action="store_true")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        info = package(ROOT, a.strict_github, t)
        probes(t)
        results = []
        for flags in ([], ["--stdlib-only"]):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "examples/run_minimal_demo.py"),
                    *flags,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            require(proc.returncode == 0, proc.stderr)
            results.append(json.loads(proc.stdout))
        require(results[0] == results[1], "fingerprint mismatch")
        print(dump(dict(**info, **results[0], modes_matched=2)))


if __name__ == "__main__":
    execute(main)
