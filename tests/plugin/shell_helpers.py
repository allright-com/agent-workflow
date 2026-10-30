"""Select real shells without mistaking Apple's Bash 3.2 for a newer Bash."""
import os
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import sys


@lru_cache(maxsize=None)
def bash_version(path):
    try:
        result = subprocess.run([path, "--noprofile", "--norc", "-c",
                                 'printf "%s.%s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'],
                                env={"PATH": os.defpath}, capture_output=True, text=True, timeout=5)
        return tuple(map(int, result.stdout.split("."))) if result.returncode == 0 else ()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ()


_REPORTED = set()


@lru_cache(maxsize=None)
def working_native(path, name):
    if name == "bash":
        return bool(bash_version(path))
    if name != "zsh":
        return False
    try:
        result = subprocess.run([path, "-f", "-c", 'test -n "$ZSH_VERSION"'],
                                env={"PATH": os.defpath, "HOME": str(Path.cwd())},
                                capture_output=True, timeout=5)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def bash_argv(test, minimum=(3, 2)):
    candidates = (os.environ.get("AW_TEST_BASH"), shutil.which("bash"), "/bin/bash",
                  "/opt/homebrew/bin/bash", "/usr/local/bin/bash")
    for path in dict.fromkeys(path for path in candidates if path):
        version = bash_version(path)
        if version >= minimum:
            if path not in _REPORTED:
                print("Bash comparison: {} ({}.{})".format(path, *version), file=sys.stderr)
                _REPORTED.add(path)
            return [path, "--noprofile", "--norc", "-c"]
    reason = "Bash >= {}.{} is unavailable; model assertions ran before this live comparison".format(*minimum)
    if sys.platform == "darwin":
        test.skipTest(reason)
    test.fail(reason)


def native_argv(test):
    """Follow Claude Code's documented shell override, SHELL and zsh-before-bash fallback."""
    candidates = (os.environ.get("CLAUDE_CODE_SHELL"), os.environ.get("SHELL"),
                  shutil.which("zsh"), "/bin/zsh", shutil.which("bash"), "/bin/bash")
    for path in dict.fromkeys(path for path in candidates if path):
        name = Path(path).name
        if not working_native(path, name):
            continue
        options = ["--noprofile", "--norc"] if name == "bash" else ["-f"]
        key = ("native", path)
        if key not in _REPORTED:
            print("Claude Code shell comparison: " + path, file=sys.stderr)
            _REPORTED.add(key)
        return [path] + options + ["-c"]
    reason = "Claude Code's bash or zsh is unavailable; model assertions ran before this live comparison"
    if sys.platform == "darwin":
        test.skipTest(reason)
    test.fail(reason)


def child_environment(home, inherited=None):
    environment = {"PATH": os.environ.get("AW_TEST_PATH", "/usr/bin:/bin"), "HOME": str(home)}
    if inherited is not None:
        environment["GH_REPO"] = inherited
    return environment
