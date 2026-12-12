"""Compile LaTeX to PDF on this machine, with no Overleaf account.

Used when CV_BACKEND=local. It needs a TeX engine on PATH, or the path to one in TEX_ENGINE.
Engines are tried in this order: pdflatex, xelatex.

The LaTeX comes from an AI, which may have read untrusted text such as a job posting, so it is
compiled defensively: shell escape off, kpathsea's paranoid file access (no absolute paths, no
'..', no dotfiles) and an environment with only what TeX needs.
LuaLaTeX and Tectonic are not supported: Lua code can read files and environment variables, and
Tectonic allows absolute paths even in its untrusted mode.
"""

import os
import platform
import shutil
import subprocess
import tempfile
import time

ENGINES = ("pdflatex", "xelatex")
MAX_RUNS = 3  # pdflatex/xelatex rerun while the log asks for it, e.g. for \\ref labels
# Environment variables passed to the engine; everything else (API keys, cookies) is left out.
_KEEP_ENV = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR",
             "LANG", "LC_ALL", "LC_CTYPE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "XDG_CACHE_HOME")
_KEEP_ENV_PREFIXES = ("TEXMF", "MIKTEX", "SOURCE_DATE_EPOCH")
# Never inherited: TEXMFOUTPUT widens what paranoid mode allows, TEXINPUTS adds folders TeX searches.
_DROP_ENV = ("TEXMFOUTPUT", "TEXINPUTS")
DEFAULT_TIMEOUT = 180  # seconds; the first run of MiKTeX may download packages
MAX_OUTPUT_BYTES = 50 * 1024 * 1024  # console output plus build folder; a one-page CV needs well under 1 MB
_POLL_SECONDS = 0.2


class TexEngineNotFound(RuntimeError):
    """No usable TeX engine was found."""


def install_hint(system: str = None) -> str:
    """How to install a TeX engine on this OS, in a few lines."""
    system = system or platform.system()
    if system == "Darwin":
        lines = [
            "  brew install --cask basictex     (then: sudo tlmgr install enumitem titlesec)",
        ]
    elif system == "Windows":
        lines = [
            "  winget install MiKTeX.MiKTeX     (installs missing LaTeX packages on first use)",
        ]
    else:
        lines = [
            "  sudo apt install texlive-latex-extra     (Fedora: sudo dnf install texlive-scheme-medium)",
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
        path = shutil.which(wanted)  # also checks that a full path is executable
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


def engine_env(build: str = None, engine: str = None) -> dict:
    """A minimal environment for the engine, with kpathsea's paranoid file access.

    The engine's own folder goes first on PATH, so a TEX_ENGINE given as a full path still finds
    its helpers (xelatex runs xdvipdfmx) when that folder isn't on PATH.
    """
    env = {k: v for k, v in os.environ.items()
           if (k.upper() in _KEEP_ENV or k.upper().startswith(_KEEP_ENV_PREFIXES)) and k.upper() not in _DROP_ENV}
    if build:
        env["TEXMFOUTPUT"] = build
    if engine:
        path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
        env[path_key] = os.pathsep.join(p for p in (os.path.dirname(engine), env.get(path_key, "")) if p)
    env["openin_any"] = "p"
    env["openout_any"] = "p"
    return env


TAIL_BYTES = 256 * 1024  # a runaway document can write gigabytes of log; only the end matters


def _tail(f) -> str:
    """The last TAIL_BYTES of a binary file object, decoded."""
    f.seek(0, os.SEEK_END)
    f.seek(max(0, f.tell() - TAIL_BYTES))
    return f.read().decode("utf-8", "replace")


def _read_log(build: str) -> str:
    path = os.path.join(build, "main.log")
    if not os.path.isfile(path):
        return ""
    with open(path, "rb") as f:
        return _tail(f)


def _folder_size(folder: str) -> int:
    total = 0
    for entry in os.scandir(folder):
        try:
            # os.stat, not entry.stat: on Windows the directory listing's size lags for files still being written.
            total += os.stat(entry.path, follow_symlinks=False).st_size
        except OSError:
            pass
    return total


def _kill_tree(proc) -> None:
    """Stops the engine and anything it started (xelatex runs xdvipdfmx)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, 9)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    proc.wait()


def _run_engine(cmd: list, build: str, env: dict, console, timeout: int) -> int:
    """Runs the engine in its own process group, stopping the whole group on timeout or runaway output."""
    kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(cmd, cwd=build, env=env, stdin=subprocess.DEVNULL, stdout=console,
                            stderr=subprocess.STDOUT, **kwargs)
    name = engine_name(cmd[0])
    deadline = time.monotonic() + timeout
    too_big = f"{name} wrote more than {MAX_OUTPUT_BYTES // (1024 * 1024)} MB and was stopped."

    def oversized():
        return os.fstat(console.fileno()).st_size + _folder_size(build) > MAX_OUTPUT_BYTES

    while proc.poll() is None:
        if time.monotonic() > deadline:
            _kill_tree(proc)
            raise RuntimeError(f"{name} did not finish within {timeout} seconds.")
        if oversized():
            _kill_tree(proc)
            raise RuntimeError(too_big)
        time.sleep(_POLL_SECONDS)
    if oversized():  # it may have exited between two checks
        raise RuntimeError(too_big)
    return proc.returncode


def compile_latex(latex: str, out_dir: str = "out", engine: str = None, timeout: int = DEFAULT_TIMEOUT) -> str:
    """Compiles a LaTeX document into a new, uniquely named PDF in out_dir. Returns its path.

    The name is unique so that concurrent compiles into the same folder never overwrite each other;
    the caller renames the file.
    """
    engine = engine or find_engine()
    os.makedirs(out_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cv-build-") as build:
        tex = os.path.join(build, "main.tex")
        with open(tex, "w", encoding="utf-8") as f:
            f.write(latex)
        for _ in range(MAX_RUNS):
            # Console output goes to an unnamed temp file, not memory, and only its tail is read back.
            with tempfile.TemporaryFile() as console:
                returncode = _run_engine(engine_command(engine, "main.tex"), build, engine_env(build, engine),
                                         console, timeout)
                output = _tail(console)
            log = _read_log(build)
            if returncode != 0 or "Rerun to get" not in log:
                break

        pdf = os.path.join(build, "main.pdf")
        if returncode != 0 or not os.path.isfile(pdf):
            detail = _errors_from_log(log) or _errors_from_log(output) or output.strip()[-1500:]
            raise RuntimeError(
                f"{engine_name(engine)} could not compile the CV (exit code {returncode}):\n{detail}"
            )

        fd, final = tempfile.mkstemp(prefix="output-", suffix=".pdf", dir=out_dir)
        with os.fdopen(fd, "wb") as dst, open(pdf, "rb") as src:
            shutil.copyfileobj(src, dst)
    return final
