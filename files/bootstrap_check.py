#!/usr/bin/env python3
"""
Katlans bootstrap verifier.

Stage 0 (always runs):
    Emits C for every .kl file in files/ and files/klc/. Any lexer/parser/
    codegen error — including an unknown built-in or an undefined variable —
    fails the job. This is the check that catches typos silently vanishing
    into the output.

Stage 1 (lexer, runs once files/klc/klex.kl exists):
    Builds the Katlans-written lexer with the reference compiler, runs it on
    every .kl file plus a set of edge cases, and diffs its stdout against
    `python files/katlans.py tokens <file>` — byte for byte, exit code for
    exit code. Self-hosting is only real if both agree exactly.

Stage 2a (parser, runs once files/klc/kparse.kl exists):
    Builds the Katlans-written parser with the reference compiler, runs it
    on every .kl file plus edge cases and generated parse-error cases, and
    diffs its stdout against `python files/katlans.py astdump <file>` —
    byte for byte, exit code for exit code, including error output.

Stage 3 (codegen, runs once files/klc/kgen.kl exists):
    Builds the Katlans-written code generator with the reference compiler,
    runs it on every .kl file plus edge cases, parse-error cases, codegen
    error cases, and a missing path — and diffs its raw C output against
    `python files/katlans.py emit <file>` byte for byte, exit code for exit
    code. The only normalization is the `(resolved: ...)` absolute path in
    use-not-found errors, which the reference prints with os.path.normcase
    while k_fjoin joins with `/`.

Stage 4 (self-hosted compiler, runs once files/klc/klc.kl exists):
    Builds klc.kl with the reference compiler, then diffs all three
    byte-comparable subcommands (tokens, astdump, emit) against
    `python files/katlans.py ...` over the corpus, edge cases, parse- and
    codegen-error cases, a missing path, and a non-.kl warning case --
    byte for byte, exit code for exit code.  Also enforces that
    klc_version in klc.kl matches KATLANS_VERSION, that the dispatcher's
    exit codes match the reference's (0 for no arguments, 2 for an unknown
    command or a missing file), and smoke-tests `klc build` / `klc run`
    -- including the binary klc builds -- against the reference on
    hello.kl.  Finally it diffs `klc test` against
    `python files/test_runner.py` for --list, --emit --fast and an exec
    run of hello.kl, byte for byte.

Usage:
    python bootstrap_check.py            # stage 0, plus whichever later stages exist
    python bootstrap_check.py --list     # show what would be checked
"""

import os
import sys
import re
import glob
import shutil
import argparse
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))          # files/
PROJECT = os.path.dirname(ROOT)                            # repo root
REF_DIR = os.path.join(ROOT, "klc")                        # Katlans-written compiler
KL = os.path.join(ROOT, "katlans.py")
BUILD_DIR = os.path.join(ROOT, ".bootstrap")

GREEN = "\033[32m" if sys.stdout.isatty() else ""
RED = "\033[31m" if sys.stdout.isatty() else ""
CYAN = "\033[36m" if sys.stdout.isatty() else ""
RESET = "\033[0m" if sys.stdout.isatty() else ""

# The reference must encode its stdout the same way the compiled lexer writes
# raw bytes, otherwise a non-ASCII token value would differ purely by codec.
REF_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")

# Synthetic sources that exercise the paths the corpus does not: comments of
# both flavours, escapes, every operator spelling, and the two lexer errors.
EDGE_CASES = {
    "edge_empty.kl": "",
    "edge_newlines.kl": "\n\n\n",
    "edge_comments.kl": (
        "~ single line comment\n"
        "~~ multi\n"
        "line comment ~~\n"
        "~no space after tilde\n"
    ),
    "edge_badchar.kl": 'display "ok" ::\nint x = 5 @ ::\n',
    "edge_unterminated.kl": 'display "oops\n',
    "edge_escapes.kl": (
        'lt a = "tab\\there" ::\n'
        'lt b = "q\\"q and s\'s" ::\n'
        'lt c = "back\\\\slash" ::\n'
        'lt d = "cr\\rhere" ::\n'
    ),
    "edge_floats.kl": "display 1.0 ::\ndisplay 0.001 ::\ndisplay 3.14159 ::\n"
                      "display 9.99 ::\ndisplay 100.0 ::\n",
    "edge_ops.kl": (
        "a = 1 ::\nb == 2 ::\nc => 3 ::\nd =< 4 ::\ne =\\ 5 ::\n"
        "f && g ::\nh &+ i ::\nj !& k ::\nl /// 5 ::\nm // 2 ::\nn ++ o ::\n"
    ),
    "edge_keywords.kl": (
        "fxn dec <f> <a, b> |> return a + b :: <|::\n"
        "deta i belongs range(1; 3; 1) |> display i :: <|::\n"
        "denta i < 3 |> i = i + 1 :: <|::\n"
    ),
}


# Sources that must fail to parse (or fail to lex) with byte-identical
# error output and exit code in both the reference and kparse.
PARSE_ERROR_CASES = {
    "err_nodcolon.kl": 'display "x"\n',
    "err_badname.kl": "int 5 = 6 ::\n",
    "err_nocond.kl": "denta |> <|::\n",
}


# Sources that parse but must fail in codegen with byte-identical error
# output and exit code in both the reference and kgen. (`range` as a
# statement is excluded: the reference adds a difflib hint that kgen does
# not reproduce, and the construct is unreachable — `range` is a keyword,
# so a bare range statement never reaches codegen.)
CODEGEN_ERROR_CASES = {
    "err_undefvar.kl": "display zzz ::\n",
    "err_unknownbuiltin.kl": "zzbogus(1) ::\n",
    # The reference prints the resolved include path through os.path.normcase
    # (lowercased, backslashes); k_fjoin joins with `/`. The path itself is
    # normalized away before comparing.
    "err_use_missing.kl": 'use "no_such_file_here.kl" ::\ndisplay "hi" ::\n',
}


# The reference lowercases the absolute path in "File not found ... (resolved: ...)"
# on Windows; kgen keeps the on-disk case and joins with '/'. Everything else
# in that message must still match byte for byte.
_RESOLVED_RE = re.compile(rb"\(resolved: [^)]*\)")


def _norm_resolved(data: bytes) -> bytes:
    return _RESOLVED_RE.sub(b"(resolved: <path>)", data)


def all_kl_files():
    files = sorted(glob.glob(os.path.join(ROOT, "*.kl")))
    files += sorted(glob.glob(os.path.join(REF_DIR, "*.kl")))
    return files


def emit(path):
    """Return (ok, c_source_or_error)."""
    r = subprocess.run([sys.executable, KL, "emit", path],
                       capture_output=True, text=True, timeout=90, cwd=PROJECT)
    if r.returncode != 0:
        return False, (r.stderr.strip() or r.stdout.strip())
    out = r.stdout.strip()
    if not out:
        return False, "empty C output"
    return True, out


def stage0_emit_all(verbose=True):
    """Every .kl file must compile through the full pipeline."""
    files = all_kl_files()
    bad = []
    for f in files:
        name = os.path.relpath(f, ROOT)
        ok, res = emit(f)
        if ok:
            if verbose:
                print(f"  {GREEN}OK{RESET}   {name}  "
                      f"({res.count(chr(10)) + 1} lines of C)")
        else:
            bad.append(name)
            print(f"  {RED}FAIL{RESET} {name}")
            for line in res.splitlines()[-8:]:
                print(f"        | {line}")
    return bad, files


def build_tool(name):
    """Compile files/klc/<name>.kl with the reference compiler.

    Returns the path to the binary, or None if it could not be built.
    """
    src = os.path.join(REF_DIR, name + ".kl")
    if not os.path.exists(src):
        return None
    if os.path.exists(BUILD_DIR):
        shutil.rmtree(BUILD_DIR)
    os.makedirs(BUILD_DIR)
    out = os.path.join(BUILD_DIR, name + (".exe" if os.name == "nt" else ""))
    r = subprocess.run([sys.executable, KL, "build", src, "-o", out],
                       capture_output=True, text=True, timeout=300, cwd=PROJECT)
    if r.returncode != 0 or not os.path.exists(out):
        print(f"  {RED}FAIL{RESET} could not build {name}.kl")
        for line in (r.stderr or r.stdout).strip().splitlines()[-12:]:
            print(f"        | {line}")
        return None
    return out


def build_klex():
    """Compile files/klc/klex.kl with the reference compiler."""
    return build_tool("klex")


def run_ref_tokens(path):
    """stdout bytes + exit code of `katlans.py tokens <path>`."""
    r = subprocess.run([sys.executable, KL, "tokens", path],
                       capture_output=True, timeout=90, cwd=PROJECT, env=REF_ENV)
    return r.stdout, r.returncode


def run_klex_tokens(klex, path):
    """stdout bytes + exit code of the compiled lexer."""
    r = subprocess.run([klex, path], capture_output=True, timeout=90,
                       cwd=PROJECT)
    return r.stdout, r.returncode


def _first_diffs(a, b, limit=4, label="klex"):
    la = a.split(b"\n")
    lb = b.split(b"\n")
    out = []
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else b"<missing>"
        y = lb[i] if i < len(lb) else b"<missing>"
        if x != y:
            out.append(f"line {i + 1}\n"
                       f"        |   ref: {x!r}\n"
                       f"        |   {label}: {y!r}")
            if len(out) >= limit:
                out.append("        |   ...")
                break
    return out


def stage1_lex(files):
    """The Katlans-written lexer must reproduce the reference token stream."""
    print(f"\n{CYAN}== Stage 1: Katlans-written lexer vs reference =={RESET}")
    klex = build_klex()
    if not klex:
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(os.path.join(REF_DIR, 'klex.kl'), PROJECT)} "
              f"does not exist yet.")
        return []

    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in EDGE_CASES.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must klex.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))

    mismatched = []
    for f in cases:
        name = os.path.relpath(f, ROOT)
        try:
            ref_out, ref_rc = run_ref_tokens(f)
            klex_out, klex_rc = run_klex_tokens(klex, f)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {name}: timed out")
            mismatched.append(name)
            continue

        if ref_out == klex_out and ref_rc == klex_rc:
            print(f"  {GREEN}OK{RESET}   {name}  identical tokens "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {name}  "
                  f"(ref exit {ref_rc}, klex exit {klex_rc})")
            for d in _first_diffs(ref_out, klex_out):
                print(f"        | {d}")
            mismatched.append(name)
    return mismatched


def run_ref_ast(path):
    """stdout bytes + exit code of `katlans.py astdump <path>`."""
    r = subprocess.run([sys.executable, KL, "astdump", path],
                       capture_output=True, timeout=90, cwd=PROJECT, env=REF_ENV)
    return r.stdout, r.returncode


def run_kparse(kparse, path):
    """stdout bytes + exit code of the compiled parser."""
    r = subprocess.run([kparse, path], capture_output=True, timeout=90,
                       cwd=PROJECT)
    return r.stdout, r.returncode


def stage2a_parse(files):
    """The Katlans-written parser must reproduce the reference AST dump."""
    print(f"\n{CYAN}== Stage 2a: Katlans-written parser vs reference =={RESET}")
    kparse = build_tool("kparse")
    if not kparse:
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(os.path.join(REF_DIR, 'kparse.kl'), PROJECT)} "
              f"does not exist yet.")
        return []

    # build_tool() re-created BUILD_DIR, so regenerate every case here.
    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in {**EDGE_CASES, **PARSE_ERROR_CASES}.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must kparse.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))

    mismatched = []
    for f in cases:
        name = os.path.relpath(f, ROOT)
        try:
            ref_out, ref_rc = run_ref_ast(f)
            kparse_out, kparse_rc = run_kparse(kparse, f)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {name}: timed out")
            mismatched.append(name)
            continue

        if ref_out == kparse_out and ref_rc == kparse_rc:
            print(f"  {GREEN}OK{RESET}   {name}  identical AST dump "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {name}  "
                  f"(ref exit {ref_rc}, kparse exit {kparse_rc})")
            for d in _first_diffs(ref_out, kparse_out, label="kparse"):
                print(f"        | {d}")
            mismatched.append(name)
    return mismatched


def run_klc(klc, sub, path, runtime=None):
    """stdout bytes + exit code of the compiled klc for one subcommand.

    `emit` needs the runtime header path -- the same string stage 3 passes
    kgen, so the #include line is byte-identical to the reference's.
    """
    argv = [klc, sub, path]
    if runtime:
        argv += ["--runtime", runtime]
    r = subprocess.run(argv, capture_output=True, timeout=180, cwd=PROJECT)
    return r.stdout, r.returncode


def _klc_versions():
    """(KATLANS_VERSION from katlans.py, klc_version from klc.kl) or None."""
    def grab(path, pattern):
        try:
            with open(path, encoding="utf-8") as fh:
                m = re.search(pattern, fh.read(), re.M)
            return m.group(1) if m else None
        except OSError:
            return None
    return (grab(KL, r'^KATLANS_VERSION\s*=\s*"([^"]+)"'),
            grab(os.path.join(REF_DIR, "klc.kl"), r'^klc_version\s*=\s*"([^"]+)"'))


def run_ref_emit_raw(path):
    """Raw stdout bytes + exit code of `katlans.py emit <path>`.

    Unlike emit() this keeps the trailing newline and every byte of error
    output, because stage 3 compares byte for byte.
    """
    r = subprocess.run([sys.executable, KL, "emit", path],
                       capture_output=True, timeout=90, cwd=PROJECT,
                       env=REF_ENV)
    return r.stdout, r.returncode


def run_ref_test(args):
    """Raw stdout bytes + exit code of `test_runner.py` with extra args."""
    r = subprocess.run([sys.executable, os.path.join(ROOT, "test_runner.py")]
                       + list(args),
                       capture_output=True, timeout=300, cwd=PROJECT,
                       env=REF_ENV)
    return r.stdout, r.returncode


def run_klc_test(klc, args):
    """Raw stdout bytes + exit code of `klc test ...` (same arguments)."""
    r = subprocess.run([klc, "test"] + list(args), capture_output=True,
                       timeout=300, cwd=PROJECT)
    return r.stdout, r.returncode


def run_kgen(kgen, path):
    """Raw stdout bytes + exit code of the compiled code generator."""
    runtime = os.path.join(ROOT, "runtime", "katlans.h")
    r = subprocess.run([kgen, path, runtime], capture_output=True,
                       timeout=90, cwd=PROJECT)
    return r.stdout, r.returncode


def stage3_kgen(files):
    """The Katlans-written code generator must emit byte-identical C."""
    print(f"\n{CYAN}== Stage 3: Katlans-written codegen vs reference =={RESET}")
    kgen = build_tool("kgen")
    if not kgen:
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(os.path.join(REF_DIR, 'kgen.kl'), PROJECT)} "
              f"does not exist yet.")
        return []

    # build_tool() re-created BUILD_DIR, so regenerate every case here.
    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in {**EDGE_CASES, **PARSE_ERROR_CASES,
                      **CODEGEN_ERROR_CASES}.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must kgen.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))

    mismatched = []
    for f in cases:
        name = os.path.relpath(f, ROOT)
        try:
            ref_out, ref_rc = run_ref_emit_raw(f)
            kgen_out, kgen_rc = run_kgen(kgen, f)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {name}: timed out")
            mismatched.append(name)
            continue

        ref_out = _norm_resolved(ref_out)
        kgen_out = _norm_resolved(kgen_out)
        if ref_out == kgen_out and ref_rc == kgen_rc:
            print(f"  {GREEN}OK{RESET}   {name}  identical C "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {name}  "
                  f"(ref exit {ref_rc}, kgen exit {kgen_rc})")
            for d in _first_diffs(ref_out, kgen_out, label="kgen"):
                print(f"        | {d}")
            mismatched.append(name)
    return mismatched


def stage4_klc(files):
    """The self-hosted compiler must match the reference byte for byte.

    Builds klc.kl, diffs tokens/astdump/emit over the corpus and every
    generated case, enforces the version sync, checks the dispatcher's
    exit codes, and smoke-tests build/run on hello.kl.
    """
    print(f"\n{CYAN}== Stage 4: self-hosted compiler (klc) vs reference =={RESET}")
    klc_src = os.path.join(REF_DIR, "klc.kl")
    if not os.path.exists(klc_src):
        print(f"  {CYAN}SKIPPED{RESET} - {os.path.relpath(klc_src, PROJECT)} "
              f"does not exist yet.")
        return []

    klc = build_tool("klc")
    if not klc:
        # build_tool already printed the compiler errors; a klc that does
        # not build is a hard failure now that klc.kl exists.
        return ["klc.kl"]

    # The exact string RUNTIME_PATH has in katlans.py: klc embeds it
    # verbatim in #include, so anything else would diff on that line.
    runtime = os.path.join(ROOT, "runtime", "katlans.h")

    # build_tool() re-created BUILD_DIR, so regenerate every case here.
    case_dir = os.path.join(BUILD_DIR, "cases")
    os.makedirs(case_dir, exist_ok=True)
    cases = list(files)
    for name, src in {**EDGE_CASES, **PARSE_ERROR_CASES,
                      **CODEGEN_ERROR_CASES}.items():
        p = os.path.join(case_dir, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(src)
        cases.append(p)
    # A path that does not exist: the reference reports it and so must klc.
    cases.append(os.path.join(case_dir, "definitely-not-here.kl"))
    # klc_read mirrors _read including the .kl-extension warning, which the
    # stage 1-3 tools omit -- so this case is stage 4's alone.
    warn = os.path.join(case_dir, "warn_notkl.txt")
    with open(warn, "w", encoding="utf-8", newline="") as fh:
        fh.write('display "hi" ::\n')
    cases.append(warn)

    mismatched = []
    subs = (("tokens", run_ref_tokens, None),
            ("astdump", run_ref_ast, None),
            ("emit", run_ref_emit_raw, runtime))
    for sub, ref_runner, rt in subs:
        for f in cases:
            name = os.path.relpath(f, ROOT)
            try:
                ref_out, ref_rc = ref_runner(f)
                klc_out, klc_rc = run_klc(klc, sub, f, rt)
            except subprocess.TimeoutExpired:
                print(f"  {RED}FAIL{RESET} {sub} {name}: timed out")
                mismatched.append(f"{sub} {name}")
                continue

            # The reference prints use-not-found paths through
            # os.path.normcase; k_fjoin joins with '/'.  Nothing else in
            # any of the three outputs contains "(resolved: ...)".
            ref_out = _norm_resolved(ref_out)
            klc_out = _norm_resolved(klc_out)
            if ref_out == klc_out and ref_rc == klc_rc:
                print(f"  {GREEN}OK{RESET}   {sub} {name}  identical "
                      f"(exit {ref_rc})")
            else:
                print(f"  {RED}DIFF{RESET} {sub} {name}  "
                      f"(ref exit {ref_rc}, klc exit {klc_rc})")
                for d in _first_diffs(ref_out, klc_out, label="klc"):
                    print(f"        | {d}")
                mismatched.append(f"{sub} {name}")

    # Version sync: klc.kl hardcodes what `klc version` prints while the
    # reference reads KATLANS_VERSION -- drift would ship two versions.
    ref_ver, klc_ver = _klc_versions()
    r = subprocess.run([klc, "version"], capture_output=True, timeout=60,
                       cwd=PROJECT)
    run_ver = r.stdout.decode("utf-8", "replace").strip()
    if ref_ver and klc_ver == ref_ver and run_ver == ref_ver \
            and r.returncode == 0:
        print(f"  {GREEN}OK{RESET}   version  {ref_ver}  "
              f"(katlans.py == klc.kl == `klc version`)")
    else:
        print(f"  {RED}DIFF{RESET} version  katlans.py={ref_ver!r} "
              f"klc.kl={klc_ver!r} `klc version`={run_ver!r} "
              f"(exit {r.returncode})")
        mismatched.append("version")

    # Dispatcher exit codes mirror the reference CLI: 0 for no arguments,
    # 2 for an unknown command or a missing file argument.  Only the
    # codes are comparable (the usage wording differs by design).
    usage_checks = [([klc], 0), ([klc, "bogus"], 2), ([klc, "tokens"], 2),
                    ([klc, "astdump"], 2), ([klc, "emit"], 2),
                    ([klc, "build"], 2), ([klc, "run"], 2)]
    for argv, want in usage_checks:
        r = subprocess.run(argv, capture_output=True, timeout=60, cwd=PROJECT)
        label = "klc " + " ".join(argv[1:])
        if r.returncode == want:
            print(f"  {GREEN}OK{RESET}   exit {want}  {label}")
        else:
            print(f"  {RED}DIFF{RESET} exit {want} expected, got "
                  f"{r.returncode}  {label}")
            mismatched.append(f"exit {label}")

    # `klc test` mirrors files/test_runner.py: discovery, mode selection,
    # per-test lines, summary and phase table.  Both sides run from the
    # repo root -- the reference anchors on __file__, klc resolves the
    # files/ base from the cwd -- so stdout diffs byte for byte.
    for targs in (["--list"], ["--emit", "--fast"], ["hello.kl"]):
        label = "test " + " ".join(targs)
        try:
            ref_out, ref_rc = run_ref_test(targs)
            klc_out, klc_rc = run_klc_test(klc, targs)
        except subprocess.TimeoutExpired:
            print(f"  {RED}FAIL{RESET} {label}: timed out")
            mismatched.append(label)
            continue
        if ref_out == klc_out and ref_rc == klc_rc:
            print(f"  {GREEN}OK{RESET}   {label}  identical "
                  f"(exit {ref_rc})")
        else:
            print(f"  {RED}DIFF{RESET} {label}  "
                  f"(ref exit {ref_rc}, klc exit {klc_rc})")
            for d in _first_diffs(ref_out, klc_out, label="klc"):
                print(f"        | {d}")
            mismatched.append(label)

    mismatched += stage4_smoke(klc, runtime)
    return mismatched


def stage4_smoke(klc, runtime):
    """`klc build` / `klc run` must behave like the reference on hello.kl."""
    hello = os.path.join(ROOT, "hello.kl")
    out = os.path.join(BUILD_DIR,
                       "hello_smoke" + (".exe" if os.name == "nt" else ""))
    # hello.kl uses ask<...>: feed every run the same stdin so outputs
    # are deterministic (the reference inherits stdin, klc forwards it).
    feed = b"Tester\n"
    bad = []

    def run(cmd):
        r = subprocess.run(cmd, capture_output=True, cwd=PROJECT, env=REF_ENV,
                           input=feed, timeout=300)
        return r.stdout, r.returncode

    def report(label, ref, got, extra=""):
        if ref == got:
            print(f"  {GREEN}OK{RESET}   {label}  identical "
                  f"(exit {ref[1]}){extra}")
        else:
            print(f"  {RED}DIFF{RESET} {label}  "
                  f"(ref exit {ref[1]}, klc exit {got[1]}){extra}")
            for d in _first_diffs(ref[0], got[0], label="klc"):
                print(f"        | {d}")
            bad.append(label)

    if os.path.exists(out):
        os.remove(out)
    ref_build = run([sys.executable, KL, "build", hello, "-o", out])
    if os.path.exists(out):
        os.remove(out)
    klc_build = run([klc, "build", hello, "-o", out, "--runtime", runtime])
    report("build smoke", ref_build, klc_build)

    ref_run = run([sys.executable, KL, "run", hello])
    if os.path.exists(out):
        report("built binary", ref_run, run([out]))
    else:
        print(f"  {RED}FAIL{RESET} built binary missing after klc build")
        bad.append("built binary")

    report("run smoke", ref_run,
           run([klc, "run", hello, "--runtime", runtime]))
    return bad


def main():
    p = argparse.ArgumentParser(description="Katlans bootstrap verifier")
    p.add_argument("--list", action="store_true")
    args = p.parse_args()

    if args.list:
        for f in all_kl_files():
            print(f"  {os.path.relpath(f, ROOT)}")
        for name in sorted(EDGE_CASES):
            print(f"  .bootstrap/cases/{name}  (generated edge case)")
        for name in sorted(PARSE_ERROR_CASES):
            print(f"  .bootstrap/cases/{name}  (generated parse-error case)")
        for name in sorted(CODEGEN_ERROR_CASES):
            print(f"  .bootstrap/cases/{name}  (generated codegen-error case)")
        return 0

    print(f"\n{CYAN}== Stage 0: full pipeline on every .kl file =={RESET}")
    bad, files = stage0_emit_all()
    print(f"\n  emit: {len(files) - len(bad)}/{len(files)} passed")

    lex_bad = stage1_lex(files)

    parse_bad = stage2a_parse(files)

    comp_bad = stage3_kgen(files)

    klc_bad = stage4_klc(files)

    failed = bad + lex_bad + parse_bad + comp_bad + klc_bad
    if failed:
        print(f"\n{RED}FAILED{RESET}: {', '.join(sorted(set(failed)))}")
        return 1
    print(f"\n{GREEN}Bootstrap check passed{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
