"""Compile LaTeX to PDF on this machine, with no Overleaf account.

Used when CV_BACKEND=local. It needs a TeX engine on PATH, or the path to one in TEX_ENGINE.
Engines are tried in this order: pdflatex, tectonic, xelatex, lualatex.
"""

import os
import platform
import shutil
import subprocess
import tempfile

ENGINES = ("pdflatex", "tectonic", "xelatex", "lualatex")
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
        if not path:
            raise TexEngineNotFound(f"TEX_ENGINE is set to '{wanted}', but no such program was found.\n" + install_hint())
        if engine_name(path) not in ENGINES:
            raise TexEngineNotFound(
                f"TEX_ENGINE '{wanted}' is not supported. Use one of: {', '.join(ENGINES)}."
            )
        return path
    for name in ENGINES:
        path = shutil.which(name)
        if path:
            return path
    raise TexEngineNotFound("CV_BACKEND=local needs a TeX engine, and none was found on PATH.\n" + install_hint())


def engine_command(engine: str, tex_file: str) -> list:
    """The command that compiles tex_file into a PDF next to it. Shell escape stays off."""
    if engine_name(engine) == "tectonic":
        # Tectonic never allows shell escape unless asked, and keeps the log for error reports.
        return [engine, "--keep-logs", tex_file]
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


def compile_latex(latex: str, out_dir: str = "out", engine: str = None, timeout: int = DEFAULT_TIMEOUT) -> str:
    """Compiles a LaTeX document and saves it as out_dir/output.pdf. Returns that path."""
    engine = engine or find_engine()
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cv-build-") as build:
        tex = os.path.join(build, "main.tex")
        with open(tex, "w", encoding="utf-8") as f:
            f.write(latex)
        try:
            proc = subprocess.run(
                engine_command(engine, "main.tex"),
                cwd=build,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{engine_name(engine)} did not finish within {timeout} seconds.") from None

        pdf = os.path.join(build, "main.pdf")
        if proc.returncode != 0 or not os.path.isfile(pdf):
            log_path = os.path.join(build, "main.log")
            log = ""
            if os.path.isfile(log_path):
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    log = f.read()
            output = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
            detail = _errors_from_log(log) or _errors_from_log(output) or output.strip()[-1500:]
            raise RuntimeError(
                f"{engine_name(engine)} could not compile the CV (exit code {proc.returncode}):\n{detail}"
            )

        final = os.path.join(out_dir, "output.pdf")
        shutil.copyfile(pdf, final)
    return final
