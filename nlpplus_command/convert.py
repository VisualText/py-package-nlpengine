"""Convert NLP++ analyzers to dot notation: ``nlpplus convert my-analyzers``.

``L("con")`` becomes ``L.con``, ``N("pos",2)`` becomes ``N2.pos``, ``N(2)``
becomes ``N2`` and ``L("from value")`` becomes ``L."from value"``. Both
notations name the same variables, and the older one stays valid.

The command finds the analyzers in a folder, checks on copies that converting
them changes nothing in what they do, asks, saves the originals and converts.

The npm command nlpplus-convert-variables and VS Code do the same (in
VisualText/vscode-nlp, src/format). tests/data/dot-variables.json holds the
cases that both must pass; there it is src/format/dotVariablesCases.json.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

# ---- the conversion itself -------------------------------------------------
#
# The source is the file's bytes read as latin-1. Everything looked for here is
# ASCII, and a name with any other character is kept in quotes, so a file in
# any encoding is written back byte for byte, apart from the conversions.

_REGIONS = ("CHECK|CODE|DECL|MULTI|NODES|PATH|POSTCODE|POST|PRE|RULES|SELECT"
            "|RECURSE|GROUP|ARR|END")
_CODE_REGIONS = {"DECL", "CODE", "PRE", "POST", "POSTCODE", "CHECK"}

_TOKEN = re.compile(
    r"""(?P<newline>\r\n|\n|\r)
      | (?P<space>[ \t\f\v]+)
      | (?P<comment>/\*.*?(?:\*/|\Z) | \#[^\r\n]*)
      | (?P<string>"(?:\\.|[^"\\\r\n])*(?:"|\\\Z)?)
      | (?P<directive>@@?(?i:""" + _REGIONS + r""")(?![A-Za-z_]))
      | (?P<other>@@(?![A-Za-z_]) | <-)
      | (?P<punct>[()\[\]{};,])
      | (?P<word>(?:\\.|.)(?:\\.|\\\Z|(?!/\*)[^\\@"()\[\]{};,\r\n \t\f\v])*)
    """, re.VERBOSE | re.DOTALL)

# Names that can be written without quotes.
_BARE_NAME = re.compile(r"\$?[A-Za-z_][A-Za-z0-9_]*\Z")
# Operators clump with the letter when there is no space: "!L", "<<G".
_VAR_LETTER = re.compile(r"(?:^|[^\w$.:\\\x80-\xff])([GLNSX])\Z", re.ASCII)
# A closing paren directly followed by one of these must stay.
_GLUES = re.compile(r"[\w$.\x80-\xff]", re.ASCII)
_NUMBER = re.compile(r"[0-9]+\Z")
_STRING = re.compile(r'"[^\r\n]*"\Z')

Token = Tuple[str, str, int]  # kind, text, start


def _tokenize(src: str) -> List[Token]:
    return [(m.lastgroup or "", m.group(), m.start())
            for m in _TOKEN.finditer(src)]


def _split_regions(src: str) -> List[Tuple[bool, str, int]]:
    """The parts of a pass file: (is it code, its text, its start).

    A directive starts a region only when it is the first thing on its line.
    """
    starts = [(0, False)]
    first = True
    for kind, text, start in _tokenize(src):
        if kind == "newline":
            first = True
        elif kind != "space":
            if kind == "directive" and first:
                is_code = text.lstrip("@").upper() in _CODE_REGIONS
                starts.append((start, is_code))
            first = False
    ends = [s for s, _ in starts[1:]] + [len(src)]
    return [(code, src[start:end], start)
            for (start, code), end in zip(starts, ends) if end > start]


def _dotted(letter: str, args: List[Token]) -> Optional[str]:
    """The dot notation of a variable, or None if it has none."""
    numbered = letter in "NX"
    if not args:
        return None
    kind, text, _ = args[0]
    if len(args) == 1 and kind == "word" and _NUMBER.match(text):
        return letter + text if numbered else None
    if kind != "string" or not _STRING.match(text):
        return None
    number = ""
    if (len(args) == 3 and numbered and args[1][1] == ","
            and args[2][0] == "word" and _NUMBER.match(args[2][1])):
        number = args[2][1]
    elif len(args) != 1:
        return None
    name = text[1:-1]
    return f"{letter}{number}.{name if _BARE_NAME.match(name) else text}"


class Conversion(NamedTuple):
    text: str
    converted: int
    skipped: List[Tuple[int, str]]  # line and text of what has no dot notation


def convert_source(src: str) -> Conversion:
    """Convert the text of one pass file (read as latin-1)."""
    out: List[str] = []
    converted = 0
    skipped: List[Tuple[int, str]] = []
    for is_code, region, region_start in _split_regions(src):
        if not is_code:
            out.append(region)
            continue
        tokens = _tokenize(region)
        n = len(tokens)
        i = 0
        while i < n:
            kind, text, start = tokens[i]
            letter = _VAR_LETTER.search(text) if kind == "word" else None
            opening = i + 1
            while letter and opening < n and tokens[opening][0] == "space":
                opening += 1
            if not letter or opening >= n or tokens[opening][:2] != ("punct", "("):
                out.append(text)
                i += 1
                continue
            args: List[Token] = []
            close = opening + 1
            while (close < n and tokens[close][:2] != ("punct", ")")
                   and len(args) < 4):
                if tokens[close][0] != "space":
                    args.append(tokens[close])
                close += 1
            dotted = None
            if (close < n and tokens[close][:2] == ("punct", ")")
                    and not (close + 1 < n and _GLUES.match(tokens[close + 1][1]))):
                dotted = _dotted(letter.group(1), args)
            if dotted is None:
                out.append(text)
                i += 1
                if args:  # N() and S() are nodes, with nothing to convert.
                    at = region_start + start + len(text) - 1
                    line = re.split(r"[\r\n]", src[at:at + 60], maxsplit=1)[0]
                    skipped.append((src.count("\n", 0, at) + 1, line))
                continue
            out.append(text[:-1] + dotted)
            converted += 1
            i = close + 1
    return Conversion("".join(out), converted, skipped)


# ---- the analyzers in a folder ---------------------------------------------


class Change(NamedTuple):
    file: Path
    before: str
    after: str


class Analyzer:
    """An analyzer, and what converting it would change."""

    def __init__(self, root: Path, spec: Path):
        self.root = root
        self.spec = spec
        folder = spec.parent if spec.name.lower() == "spec" else spec
        try:
            inside = str(folder.relative_to(root))
        except ValueError:
            inside = "."
        self.name = folder.name if inside == "." else inside
        self.changes: List[Change] = []
        self.stays: List[str] = []  # variables that have no dot notation
        self.problem = ""  # why it is left alone
        self.notes: List[str] = []  # what was not checked
        try:
            self._plan()
        except OSError as e:
            self.problem = f"it could not be read ({e})"

    def _plan(self) -> None:
        for file in _pass_files(self.spec):
            before = file.read_bytes().decode("latin-1")
            result = convert_source(before)
            inside = file.relative_to(self.spec)
            self.stays += [f"{inside}:{line}: {text}"
                           for line, text in result.skipped]
            if result.converted:
                self.changes.append(Change(file, before, result.text))

    @property
    def ready(self) -> bool:
        return bool(self.changes) and not self.problem


def _entries(folder: Path) -> List[os.DirEntry]:
    with os.scandir(folder) as found:
        return sorted(found, key=lambda e: e.name)


def _pass_files(folder: Path) -> List[Path]:
    """Every pass file, also those not in analyzer.seq. Follows no links: they
    may lead out of the analyzer."""
    files: List[Path] = []
    for e in _entries(folder):
        if e.is_dir(follow_symlinks=False):
            files += _pass_files(Path(e.path))
        elif (e.is_file(follow_symlinks=False)
              and e.name.lower().endswith((".nlp", ".pat"))):
            files.append(Path(e.path))
    return files


def _spec_folders(folder: Path) -> List[Path]:
    entries = _entries(folder)
    if any(e.name.lower() == "analyzer.seq" and e.is_file() for e in entries):
        return [folder]
    found: List[Path] = []
    for e in entries:
        if (e.is_dir(follow_symlinks=False)
                and e.name not in ("node_modules", ".git")):
            found += _spec_folders(Path(e.path))
    return found


def find_analyzers(folder: Path) -> List[Analyzer]:
    root = Path(os.path.abspath(folder))
    return [Analyzer(root, spec) for spec in _spec_folders(root)]


# ---- does the converted analyzer do the same? ------------------------------
#
# On a copy, for the original and for the converted version:
#  1. The engine generates C++. Every pass, rule and expression is in it, so the
#     same code means the same analyzer.
#  2. It analyzes a few of the analyzer's own texts, and must write the same.
# Both are put in the same place, one after the other, so the paths in their
# output are the same too. Each runs in a Python process of its own, so nothing
# is left from the one before, and an engine crash doesn't end this command.

_MAX_TEXTS, _MAX_TEXT_BYTES = 3, 40000
_TEXT_SECONDS, _CODE_SECONDS = 60, 120
_NOT_COPIED = {".git", "node_modules", "input", "logs", "output", "run", "bin",
               "build"}
_CODE = "(code)"


def _pick_texts(analyzer: Path) -> List[str]:
    """The largest of the analyzer's texts that still run quickly."""
    found = []
    folder = analyzer / "input"
    for file in folder.rglob("*") if folder.is_dir() else []:
        inside = file.relative_to(folder)
        if (file.suffix.lower() in (".txt", ".html", ".htm", ".xml", ".md", ".csv")
                and not any(p.lower().endswith("_log") for p in inside.parts)
                and file.is_file()):
            size = file.stat().st_size
            if 0 < size <= _MAX_TEXT_BYTES:
                found.append((-size, str(file.relative_to(analyzer))))
    return [name for _, name in sorted(found)[:_MAX_TEXTS]]


def _digest(data: bytes) -> str:
    """Of what a file says, without the dates and timings in it."""
    data = re.sub(rb"\w{3} \w{3} +\d+ \d\d:\d\d:\d\d \d{4}", b"<date>", data)
    data = re.sub(rb"\d\d:\d\d:\d\d \d\d/\d\d/\d\d", b"<date>", data)
    data = re.sub(rb"(?m)^.*\d ?sec\b.*$", b"", data)
    return hashlib.sha1(data).hexdigest()


def _stamps(folder: Path) -> Dict[str, Tuple[int, int]]:
    found = {}
    for file in folder.rglob("*"):
        if file.is_file():
            stat = file.stat()
            found[str(file.relative_to(folder))] = (stat.st_mtime_ns, stat.st_size)
    return found


def _observe_here(folder: Path, texts: List[str]) -> dict:
    """What the analyzer in `folder` generates, and writes for each text.

    Runs in a process of its own; see _observe.
    """
    import NLPPlus

    engine = NLPPlus.engine
    engine.set_analyzers_folder(folder.parent)
    result: dict = {"error": "", "ran": {}}

    def written(run) -> Dict[str, str]:
        before = _stamps(folder)
        said = run()
        files = {name: _digest((folder / name).read_bytes())
                 for name, stamp in _stamps(folder).items()
                 # dbg.log is only timings.
                 if before.get(name) != stamp and Path(name).name != "dbg.log"}
        files["(result)"] = _digest(said.encode("utf-8", "replace"))
        return files

    def compile_code() -> str:
        engine.compile(folder.name, analyzer_only=True)
        return ""

    try:
        files = written(compile_code)
    except NLPPlus.AnalyzerError as e:
        why = re.search(r"\[([^\]\n]*(?:error|not found|couldn't)[^\]\n]*)\]",
                        e.log, re.IGNORECASE)
        result["error"] = why.group(1) if why else "the engine can't load it"
        return result
    result["ran"][_CODE] = {n: h for n, h in files.items()
                            if Path(n).parts[0] == "run"
                            and n.lower().endswith((".cpp", ".h"))}
    if not result["ran"][_CODE]:
        result["error"] = "the engine generated no code"
        return result
    for name in texts:
        text = (folder / name).read_bytes().decode("utf-8", "replace")
        try:
            result["ran"][name] = written(lambda: engine.analyze(
                text, folder.name, timeout=_TEXT_SECONDS).output_text)
        except NLPPlus.AnalysisStopped:
            result["ran"][name] = None
        except NLPPlus.AnalyzerError:
            result["error"] = "the engine can't load it"
            return result
    return result


def _observe(analyzer: Analyzer, converted: bool, texts: List[str],
             tmp: Path) -> dict:
    source = analyzer.spec.parent
    parent = tmp / "analyzers"
    shutil.rmtree(parent, ignore_errors=True)
    copy = parent / source.name

    def leave_out(folder: str, names: List[str]) -> List[str]:
        top = Path(folder) == source
        return [n for n in names if n.lower().endswith("_log")
                or (top and n.lower() in _NOT_COPIED)]

    shutil.copytree(source, copy, ignore=leave_out)
    for sub in ("input", "logs", "output"):
        (copy / sub).mkdir()
    for name in texts:
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, copy / name)
    if converted:
        for change in analyzer.changes:
            target = copy / change.file.relative_to(source)
            target.write_bytes(change.after.encode("latin-1"))

    answer = tmp / "answer.json"
    if answer.exists():
        answer.unlink()
    command = [sys.executable, "-m", __name__, str(copy), str(answer)]
    try:
        # A run is stopped by the engine; this is for one that hangs elsewhere.
        done = subprocess.run(
            command + texts, cwd=tmp, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=_CODE_SECONDS + (_TEXT_SECONDS + 30) * len(texts))
    except subprocess.TimeoutExpired:
        return {"error": "it took too long", "ran": {}}
    if not answer.exists():
        return {"error": f"the engine stopped with code {done.returncode}",
                "ran": {}}
    return json.loads(answer.read_text(encoding="utf-8"))


def _differences(a: dict, b: dict) -> List[str]:
    return sorted(n for n in set(a) | set(b) if a.get(n) != b.get(n))


def _list(names: List[str]) -> str:
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(names[:3]) + more


def _unused_files(analyzer: Analyzer) -> List[str]:
    """The changed files that analyzer.seq doesn't run: the engine never reads
    them."""
    used = set()
    for e in _entries(analyzer.spec):
        if e.name.lower() == "analyzer.seq":
            text = Path(e.path).read_bytes().decode("latin-1")
            for line in text.splitlines():
                words = line.split()
                if len(words) > 1 and words[0][0] not in "#/":
                    used.add(words[1].lower())
    return [str(c.file.relative_to(analyzer.spec)) for c in analyzer.changes
            if c.file.stem.lower() not in used]


def check(analyzer: Analyzer) -> None:
    """Set the analyzer's problem if converting it changes what it does."""
    if analyzer.spec.name.lower() != "spec":
        analyzer.problem = ("it can't be checked, because its folder isn't "
                            "named spec")
        return
    texts = _pick_texts(analyzer.spec.parent)
    with tempfile.TemporaryDirectory(prefix="nlpplus-convert-",
                                     ignore_cleanup_errors=True) as name:
        tmp = Path(name).resolve()
        before = _observe(analyzer, False, texts, tmp)
        if before["error"]:
            analyzer.problem = ("it already has a problem, before converting "
                                f"({before['error']})")
            return
        after = _observe(analyzer, True, texts, tmp)
        if after["error"]:
            analyzer.problem = ("the converted version doesn't load "
                                f"({after['error']})")
            return
        code = _differences(before["ran"][_CODE], after["ran"][_CODE])
        if code:
            analyzer.problem = ("the converted version would not do the same "
                                f"({_list(code)})")
            return
        again = None
        for text in texts:
            a, b = before["ran"][text], after["ran"][text]
            if a is None or b is None:
                analyzer.notes.append(
                    f"{text} was not compared, because it ran for over "
                    f"{_TEXT_SECONDS} seconds.")
                continue
            files = _differences(a, b)
            if files:
                # Does the original itself write something else each time?
                again = again or _observe(analyzer, False, texts, tmp)
                unsteady = _differences(a, again["ran"].get(text) or a)
                own = [f for f in files if f in unsteady]
                files = [f for f in files if f not in unsteady]
                if own:
                    analyzer.notes.append(
                        f"{_list(own)} was not compared, because the original "
                        "also writes it differently each time.")
            if files:
                analyzer.problem = ("the converted version gives another result "
                                    f"for {text} ({_list(files)})")
                return
    unused = _unused_files(analyzer)
    if unused:
        analyzer.notes.append(
            f"it doesn't use {_list(unused)}, so "
            f"{'that was' if len(unused) == 1 else 'those were'} not checked.")


# ---- the engines a project asks for ----------------------------------------
#
# An engine that is too old reads dot notation as a syntax error.

_FIRST_PIP, _FIRST_NPM, _FIRST_ENGINE = "2.2.109", "1.3.106", "5.2.0"

_PROJECT_FILE = re.compile(
    r"(.*requirements.*\.(txt|in)|constraints.*\.txt|pyproject\.toml"
    r"|setup\.(py|cfg)|Pipfile|environment\.ya?ml|package\.json"
    r"|package-lock\.json|(uv|poetry)\.lock|.*Dockerfile.*"
    r"|.*\.(ya?ml|sh|ps1))\Z", re.IGNORECASE)
_SKIP_FOLDER = re.compile(
    r"(\.git|node_modules|site-packages|\.?venv|input|output|logs|kb|.*_log)\Z",
    re.IGNORECASE)
_SPEC = r"(?:===?|~=|<=?|>=?|!=)\s*[\w.*]+"
_PIP_PIN = re.compile(rf"\bnlpplus(?:\[[^\]]*\])?\s*({_SPEC}(?:\s*,\s*{_SPEC})*)",
                      re.IGNORECASE)


def _version(text: str) -> List[int]:
    numbers = [int(n) for n in text.split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return numbers


def _below_series(series: List[int], first: str) -> bool:
    """Every version that starts with `series` is below `first`."""
    return series < [int(n) for n in first.split(".")][:len(series)]


def _pip_is_old(spec: str) -> bool:
    """The highest version the pin allows is too old. No pin is not old."""
    for part in spec.split(","):
        m = re.match(r"\s*(===?|~=|<=|<)\s*v?(\d+(?:\.\d+)*)(\.\*)?", part)
        if not m:
            continue
        op, version, any_ = m.groups()
        release = [int(n) for n in version.split(".")]
        if op == "~=":
            old = _below_series(release[:-1], _FIRST_PIP)
        elif op == "<":
            old = _version(version) <= _version(_FIRST_PIP)
        elif any_:
            old = _below_series(release, _FIRST_PIP)
        else:
            old = _version(version) < _version(_FIRST_PIP)
        if old:
            return True
    return False


def _npm_is_old(spec: str) -> bool:
    m = re.match(r"([~^]?)v?(\d+)\.(\d+)\.(\d+)\Z", spec.strip())
    if not m:
        return False
    release = [int(n) for n in m.groups()[1:]]
    if not m.group(1):
        return release < _version(_FIRST_NPM)
    return _below_series(release[:1 if m.group(1) == "^" else 2], _FIRST_NPM)


def _old_pin(name: str, line: str, following: str) -> str:
    """What a line of a project file needs instead of the engine it pins, or
    "" when that engine is new enough or it pins none."""
    pip, npm = f"NLPPlus {_FIRST_PIP}", f"nlpplus {_FIRST_NPM}"
    if name in ("package.json", "package-lock.json"):
        m = re.search(r'"nlpplus"\s*:\s*"([^"]+)"', line)
        if m and _npm_is_old(m.group(1)):
            return npm
        if re.search(r'"node_modules/nlpplus"\s*:', line):
            m = re.search(r'"version"\s*:\s*"([^"]+)"', following)
            if m and _npm_is_old(m.group(1)):
                return npm
        return ""
    if re.match(r"\s*(#|//)", line):
        return ""
    if name.endswith(".lock"):
        m = re.match(r'version = "([^"]+)"', following)
        is_ours = re.match(r'name = "nlpplus"\Z', line, re.IGNORECASE)
        return pip if is_ours and m and _pip_is_old("==" + m.group(1)) else ""
    m = _PIP_PIN.search(line)
    if m and _pip_is_old(m.group(1)):
        return pip
    # Pipfile's and poetry's NLPPlus = "==2.2.23" or "2.2.23"
    m = re.match(r'\s*nlpplus\s*=\s*"([^"]+)"', line, re.IGNORECASE)
    if m and _pip_is_old(re.sub(r"^(?=\d)", "==", m.group(1))):
        return pip
    m = re.search(r"\bnlpplus@(\d+\.\d+\.\d+)", line)
    if m and _npm_is_old(m.group(1)):
        return npm
    m = re.search(r"nlp-engine[\w-]*/releases/download/v?(\d+\.\d+\.\d+)", line,
                  re.IGNORECASE)
    if m and _version(m.group(1)) < _version(_FIRST_ENGINE):
        return f"engine {_FIRST_ENGINE}"
    return ""


def old_pins_in(name: str, text: str) -> List[Tuple[int, str, str]]:
    """The lines that pin an engine that is too old: number, text, what it needs."""
    lines = re.split(r"\r?\n", text)
    found = []
    for i, (line, following) in enumerate(zip(lines, lines[1:] + [""]), 1):
        needs = _old_pin(name.lower(), line, following)
        if needs:
            found.append((i, line.strip(), needs))
    return found


def find_old_pins(folder: Path) -> List[str]:
    """In the folder's project: its git repository, or the folder itself."""
    folder = Path(os.path.abspath(folder))
    project = next((p for p in [folder, *folder.parents]
                    if (p / ".git").exists()), folder)
    found = []
    for where, folders, files in os.walk(project):
        folders[:] = sorted(f for f in folders if not _SKIP_FOLDER.match(f))
        for name in sorted(files):
            if not _PROJECT_FILE.match(name):
                continue
            file = Path(where, name)
            try:
                text = file.read_bytes().decode("latin-1")
            except OSError:
                continue  # Nothing to learn from it.
            for line, said, needs in old_pins_in(name, text):
                found.append(f"{os.path.relpath(file, project)}, line {line}: "
                             f"{said}  (needs {needs} or later)")
    return found


# ---- converting ------------------------------------------------------------


def _write_all(analyzer: Analyzer) -> None:
    """Write all the changes of an analyzer, or none."""
    for c in analyzer.changes:
        if c.file.read_bytes() != c.before.encode("latin-1"):
            raise OSError(f"{c.file.name} changed in the meantime")
    written = []
    try:
        for c in analyzer.changes:
            written.append(c)
            c.file.write_bytes(c.after.encode("latin-1"))
    except OSError:
        for c in written:
            try:
                c.file.write_bytes(c.before.encode("latin-1"))
            except OSError:
                pass  # The first error is the one to report.
        raise


def _save_originals(root: Path, analyzers: List[Analyzer]) -> Path:
    """In the home folder, out of the way of the project and its git."""
    home = Path.home() / "nlpplus-backups"
    home.mkdir(parents=True, exist_ok=True)
    base = f"{root.name or 'analyzers'}-{time.strftime('%Y-%m-%d-%H%M%S')}"
    backup = home / base
    number = 2
    while backup.exists():
        backup = home / f"{base}-{number}"
        number += 1
    for a in analyzers:
        for c in a.changes:
            copy = backup / c.file.relative_to(root)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(c.before.encode("latin-1"))
    return backup


def _count(n: int, what: str) -> str:
    return f"{n} {what}{'' if n == 1 else 's'}"


def _report(analyzers: List[Analyzer], checked: bool) -> None:
    ready = [a for a in analyzers if a.ready]
    alone = [a for a in analyzers if a.problem]
    one = len(ready) == 1
    if ready:
        print(f"  {len(ready)} {'is' if one else 'are'} ready to convert. " + (
            f"{'It gives' if one else 'They give'} the same results as before."
            if checked else "Not checked."))
    none = len(analyzers) - len(ready) - len(alone)
    if none:
        print(f"  {none} {'has' if none == 1 else 'have'} nothing to convert.")
    if alone:
        print(f"  {len(alone)} will be left alone:")
        for a in alone:
            print(f"    {a.name}: {a.problem}")
    for a in ready:
        for note in a.notes:
            print(f"  Note for {a.name}: {note}")
    stays = [f"{a.name}: {s}" for a in analyzers if not a.problem for s in a.stays]
    if stays:
        print(f"  {_count(len(stays), 'variable')} will stay as written, and "
              "will still work:")
        for s in stays[:5]:
            print(f"    {s}")
        if len(stays) > 5:
            print(f"    and {len(stays) - 5} more")


def _ask(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _somebody_is_there() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _check_all(work: List[Analyzer], show_progress: bool) -> bool:
    """Check a few at a time. False when the user stopped it."""
    workers = max(1, min(4, (os.cpu_count() or 2) // 2))
    with ThreadPoolExecutor(workers) as pool:
        jobs = {pool.submit(check, a): a for a in work}
        try:
            for i, job in enumerate(as_completed(jobs), 1):
                if job.exception():
                    jobs[job].problem = f"it could not be checked ({job.exception()})"
                if show_progress and len(work) > 1:
                    print(f"  checked {i} of {len(work)}", flush=True)
        except KeyboardInterrupt:
            for job in jobs:
                job.cancel()
            return False
    return True


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("folder", nargs="?", default=".",
                        help="the folder with your analyzers (default: this one)")
    scripts = parser.add_argument_group("for scripts")
    scripts.add_argument("-y", "--yes", action="store_true",
                         help="convert without asking")
    scripts.add_argument("--no-check", action="store_true",
                         help="convert without checking")
    scripts.add_argument("--ignore-pins", action="store_true",
                         help="convert even if the project asks for an NLPPlus "
                              "that is too old")


def run(folder: str, yes: bool = False, no_check: bool = False,
        ignore_pins: bool = False) -> int:
    """The command. Returns 0 when all is well, 1 when an analyzer was left
    alone, 2 when there is no such folder."""
    def error(text: str) -> None:
        print(text, file=sys.stderr)

    root = Path(os.path.abspath(folder))
    if not root.is_dir():
        error(f"There is no folder {folder}")
        return 2
    try:
        analyzers = find_analyzers(root)
    except OSError as e:
        error(f"Could not read the folder: {e}")
        return 1
    if not analyzers:
        error(f"There are no NLP++ analyzers in {root}")
        return 1
    work = [a for a in analyzers if a.ready]
    found = f"Found {_count(len(analyzers), 'analyzer')}."
    if not work and not any(a.problem for a in analyzers):
        print(f"{found} There is nothing to convert.")
        return 0

    pins = [] if ignore_pins else find_old_pins(root)
    if pins:
        error("This project uses an NLP++ engine that is too old to read dot "
              "notation:\n")
        for pin in pins:
            error(f"  {pin}")
        error("\nUpdate it first, then run this again. Nothing was changed.\n"
              "(If these analyzers don't run on that engine, add --ignore-pins.)")
        return 1

    asks = _somebody_is_there()
    if work and not no_check:
        print(f"{found} Checking that converting changes nothing in what they "
              "do...", flush=True)
        if not _check_all(work, asks):
            error("\nStopped. Nothing was changed.")
            return 1
    else:
        print(found)
    print()
    _report(analyzers, not no_check)
    print()

    ready = [a for a in analyzers if a.ready]
    left_alone = any(a.problem for a in analyzers)
    if not ready:
        print("Nothing was changed.")
        return 1
    if not yes and not asks:
        print("Nothing was changed. To convert, add --yes.")
        return int(left_alone)
    what = "it" if len(ready) == 1 else f"the {len(ready)} analyzers"
    if not yes and not _ask(f"Convert {what} now? (y/n) "):
        print("Nothing was changed.")
        return int(left_alone)
    try:
        backup = _save_originals(root, ready)
    except OSError as e:
        error(f"Could not save the originals: {e}\nNothing was changed.")
        return 1
    converted = 0
    for a in ready:
        try:
            _write_all(a)
            converted += 1
        except OSError as e:
            left_alone = True
            error(f"{a.name} was not converted: {e}")
    print(f"Converted {_count(converted, 'analyzer')}.\n"
          f"The originals are in {backup}\n"
          "To undo, copy them back over your folder.")
    return int(left_alone)


if __name__ == "__main__":  # Only by _observe: folder, answer, text...
    _answer = _observe_here(Path(sys.argv[1]), sys.argv[3:])
    Path(sys.argv[2]).write_text(json.dumps(_answer), encoding="utf-8")
