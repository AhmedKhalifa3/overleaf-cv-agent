"""Compile LaTeX to PDF on this machine, with no Overleaf account.

Used when CV_BACKEND=local. It needs a TeX engine on PATH, or the path to one in TEX_ENGINE.
Engines are tried in this order: pdflatex, tectonic, xelatex.

The LaTeX comes from an AI, which may have read untrusted text such as a job posting, so it is
compiled defensively: shell escape off, kpathsea's paranoid file access (no absolute paths, no
'..', no dotfiles), Tectonic's untrusted mode, and an environment with only what TeX needs.
LuaLaTeX is not supported because Lua code in a document can read files and environment variables.
"""

import os
import platform
import shutil
import subprocess
import tempfile

ENGINES = ("pdflatex", "tectonic", "xelatex")
MAX_RUNS = 3  # pdflatex/xelatex rerun while the log asks for it, e.g. for \\ref labels
# Environment variables passed to the engine; everything else (API keys, cookies) is left out.
_KEEP_ENV = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR",
             "LANG", "LC_ALL", "LC_CTYPE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "XDG_CACHE_HOME")
_KEEP_ENV_PREFIXES = ("TEXMF", "TEXINPUTS", "MIKTEX", "TECTONIC", "SOURCE_DATE_EPOCH")
DEFAULT_TIMEOUT = 180  # seconds; the first run of MiKTeX or Tectonic may download packages


class TexEngineNotFound(RuntimeError):
    """No usable TeX engine was found."""


def install_hint(system: str = None) -> str:
    """How to install a TeX engine on this OS, in a few lines."""
    system = system or platform.system()
    if system == "Darwin":
        lines = [
            "  brew install --cask basictex     (then: sudo tlmgr install enumitem titlesec)",
            "  or the lighter option: brew install tectonic",
        ]
    elif system == "Windows":
        lines = [
            "  winget install MiKTeX.MiKTeX     (installs missing LaTeX packages on first use)",
            "  or the lighter option: scoop install tectonic",
        ]
    else:
        lines = [
            "  sudo apt install texlive-latex-extra     (Fedora: sudo dnf install texlive-scheme-medium)",
            "  or the lighter option: tectonic, from https://tectonic-typesetting.github.io",
        ]
    return "\n".join(
        ["Install a TeX engine, then try again:"]
        + lines
        + ["Open a new terminal (and restart your AI app) so it sees the new PATH.",
           "If it is installed somewhere PATH does not reach, set TEX_ENGINE to its full path in .env."]
    )


def engine_name(path: str) -> str:
    """'C:\\TeX\\bin\\pdflatex.exe' -> 'pdflatex'."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def find_engine() -> str:
    """Returns the full path of the TeX engine to use, or raises TexEngineNotFound."""
    wanted = os.environ.get("TEX_ENGINE", "").strip().strip("'\"")
    if wanted:
        path = shutil.which(wanted) or (wanted if os.path.isfile(wanted) else None)
        if path:
            path = os.path.abspath(path)
        else:
            raise TexEngineNotFound(f"TEX_ENGINE is set to '{wanted}', but no such program was found.\n" + install_hint())
        if engine_name(path) not in ENGINES:
            raise TexEngineNotFound(
                f"TEX_ENGINE '{wanted}' is not supported. Use one of: {', '.join(ENGINES)}."
            )
        return path
    for name in ENGINES:
        path = shutil.which(name)
        if path:
            return os.path.abspath(path)  # a relative PATH entry would break once cwd is the build folder
    raise TexEngineNotFound("CV_BACKEND=local needs a TeX engine, and none was found on PATH.\n" + install_hint())


def engine_command(engine: str, tex_file: str) -> list:
    """The command that compiles tex_file into a PDF next to it. Shell escape stays off."""
    if engine_name(engine) == "tectonic":
        # Untrusted mode turns off shell escape and other insecure features; keep the log for error reports.
        return [engine, "--untrusted", "--keep-logs", tex_file]
    return [engine, "-interaction=nonstopmode", "-halt-on-error", "-no-shell-escape", tex_file]


def _errors_from_log(log_text: str, limit: int = 12) -> str:
    """The '!' error lines of a TeX log, with the line that follows each one."""
    lines = log_text.splitlines()
    out = []
    for i, line in enumerate(lines):
        if line.startswith("!") or line.startswith("error:"):
            out.extend(lines[i:i + 2])
        if len(out) >= limit:
            break
    return "\n".join(out[:limit])


def engine_env() -> dict:
    """A minimal environment for the engine, with kpathsea's paranoid file access."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _KEEP_ENV or k.upper().startswith(_KEEP_ENV_PREFIXES)}
    env["openin_any"] = "p"
    env["openout_any"] = "p"
    return env


def _read_log(build: str) -> str:
    path = os.path.join(build, "main.log")
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def compile_latex(latex: str, out_dir: str = "out", engine: str = None, timeout: int = DEFAULT_TIMEOUT) -> str:
    """Compiles a LaTeX document into a new, uniquely named PDF in out_dir. Returns its path.

    The name is unique so that concurrent compiles into the same folder never overwrite each other;
    the caller renames the file.
    """
    engine = engine or find_engine()
    os.makedirs(out_dir, exist_ok=True)
    runs = 1 if engine_name(engine) == "tectonic" else MAX_RUNS  # Tectonic reruns by itself
    with tempfile.TemporaryDirectory(prefix="cv-build-") as build:
        tex = os.path.join(build, "main.tex")
        with open(tex, "w", encoding="utf-8") as f:
            f.write(latex)
        for _ in range(runs):
            try:
                proc = subprocess.run(
                    engine_command(engine, "main.tex"),
                    cwd=build,
                    env=engine_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError(f"{engine_name(engine)} did not finish within {timeout} seconds.") from None
            log = _read_log(build)
            if proc.returncode != 0 or "Rerun to get" not in log:
                break

        pdf = os.path.join(build, "main.pdf")
        if proc.returncode != 0 or not os.path.isfile(pdf):
            output = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
            detail = _errors_from_log(log) or _errors_from_log(output) or output.strip()[-1500:]
            raise RuntimeError(
                f"{engine_name(engine)} could not compile the CV (exit code {proc.returncode}):\n{detail}"
            )

        fd, final = tempfile.mkstemp(prefix="output-", suffix=".pdf", dir=out_dir)
        with os.fdopen(fd, "wb") as dst, open(pdf, "rb") as src:
            shutil.copyfileobj(src, dst)
    return final
