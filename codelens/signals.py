"""Side-effect signal rules.

This table is deliberately plain data: it encodes *your* debugging knowledge
("which calls in this codebase touch the outside world?"). Add your project's
own logging macros, RPC clients, DB wrappers etc. here.

Matching (see `match_call` / `match_type`):
  * "std::ifstream"  -> matches a call or declared type whose normalised text is exactly that
  * "fopen"          -> matches a free or std::-qualified call named fopen
  * ".lock"          -> matches a member call named lock (obj.lock(), ptr->lock())
Every hit is stored with the exact token and line, so a signal is always
checkable evidence, never an opinion.
"""
from __future__ import annotations

RULES: dict[str, list[str]] = {
    "file_io": [
        "fopen", "fclose", "fread", "fwrite", "fseek", "ftell", "fflush", "remove", "rename",
        "unlink", "mkdir", "rmdir", "open", "close",
        "std::ifstream", "std::ofstream", "std::fstream",
        "std::filesystem::remove", "std::filesystem::remove_all", "std::filesystem::rename",
        "std::filesystem::create_directories", "std::filesystem::copy",
        "cv::imread", "cv::imwrite", "cv::VideoCapture", "cv::VideoWriter",
    ],
    "network": [
        "socket", "connect", "bind", "listen", "accept", "send", "recv", "sendto", "recvfrom",
        "getaddrinfo", "curl_easy_perform", "curl_easy_init",
    ],
    "process": [
        "system", "popen", "fork", "execv", "execvp", "execl", "execlp", "pthread_create",
        "std::thread", "std::jthread", "std::async",
    ],
    "locking": [
        "std::lock_guard", "std::unique_lock", "std::scoped_lock", "std::shared_lock",
        ".lock", ".unlock", ".try_lock", "pthread_mutex_lock", "pthread_mutex_unlock",
        ".wait", ".notify_one", ".notify_all",
    ],
    "env": ["getenv", "setenv", "putenv", "secure_getenv"],
    "alloc": ["malloc", "calloc", "realloc", "free", "new", "delete"],
    "stdio": ["printf", "fprintf", "puts", "perror", "std::cout", "std::cerr", "std::clog"],
    "abort": ["exit", "abort", "_exit", "quick_exit", "std::terminate", "assert"],
    "time": ["sleep", "usleep", "std::this_thread::sleep_for", "std::this_thread::sleep_until"],
}


def _build_index():
    exact: dict[str, str] = {}
    bare: dict[str, str] = {}
    member: dict[str, str] = {}
    for cat, pats in RULES.items():
        for p in pats:
            if p.startswith("."):
                member[p[1:]] = cat
            elif "::" in p:
                exact[p] = cat
            else:
                bare[p] = cat
    return exact, bare, member


_EXACT, _BARE, _MEMBER = _build_index()


def match_call(kind: str, text: str, name: str, qualifier: str) -> str | None:
    """Return the signal category for a call site, or None."""
    if text in _EXACT:
        return _EXACT[text]
    if kind == "member":
        return _MEMBER.get(name)
    if kind == "free" or (kind == "qualified" and qualifier in ("std", "")):
        return _BARE.get(name)
    return None


def match_type(type_text: str) -> str | None:
    """Return the signal category for a declared type (RAII objects like lock_guard, ifstream)."""
    return _EXACT.get(type_text)


def match_identifier(text: str) -> str | None:
    """Stream objects such as std::cout appear as plain identifiers, not calls."""
    if "::" in text:
        return _EXACT.get(text)
    return None
