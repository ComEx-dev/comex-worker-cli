#!/usr/bin/env python3
"""Download approved CPython 3.12 wheels matching lock pins and verify hashes."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import shutil
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HASH_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})")
PIN_RE = re.compile(r"(?m)^([A-Za-z0-9_.-]+)==([^\s;\\]+)(?:\s*;\s*([^\\\n]+))?")
WHEEL_RE = re.compile(r"^([A-Za-z0-9_.]+)-([^-]+)-.*\.whl$")


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path) -> list[tuple[str, str, set[str], str]]:
    text = path.read_text(encoding="utf-8")
    chunks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", text)
    pins = []
    for chunk in chunks:
        match = PIN_RE.search(chunk)
        if not match:
            continue
        hashes = set(HASH_RE.findall(chunk))
        pins.append((match.group(1), match.group(2), hashes, (match.group(3) or "").strip()))
    return pins


def host_platform() -> str:
    if sys.platform == "win32":
        return "win_amd64"
    if sys.platform == "darwin":
        return "macosx"
    return "linux"


def marker_allows(marker: str, target: str) -> bool:
    if not marker:
        return True
    match = re.search(r"""sys_platform\s*(==|!=)\s*["']([^"']+)["']""", marker)
    if not match:
        return True
    target_sys = {"win_amd64": "win32", "linux": "linux", "macosx": "darwin"}[target]
    matches = target_sys == match.group(2)
    return matches if match.group(1) == "==" else not matches


def suitable(filename: str, target: str = "win_amd64") -> bool:
    if filename.endswith("-py3-none-any.whl") or "-py2.py3-none-any.whl" in filename:
        return True
    if not ("cp312" in filename or "abi3" in filename):
        return False
    if target == "win_amd64":
        return "win_amd64" in filename
    if target == "linux":
        machine = platform.machine().lower().replace("amd64", "x86_64")
        return "linux" in filename and machine in filename
    if target == "macosx":
        machine = platform.machine().lower()
        return "macosx" in filename and machine in filename
    return False


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, "".join(self._text).strip()))
            self._href = None


def parse_simple_index(html: str, page_url: str) -> list[tuple[str, str, str | None]]:
    parser = _LinkParser()
    parser.feed(html)
    links = []
    for href, text in parser.links:
        url = urllib.parse.urljoin(page_url, href)
        parsed = urllib.parse.urlsplit(url)
        path_name = Path(urllib.parse.unquote(parsed.path)).name
        filename = text if text.endswith(".whl") else path_name
        if not filename.endswith(".whl"):
            continue
        fragment = dict(part.split("=", 1) for part in parsed.fragment.split("&") if "=" in part)
        digest = fragment.get("sha256", "").lower()
        download_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        links.append((filename, download_url, digest or None))
    return links


def fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read().decode("utf-8", "replace")


def download_wheel(url: str, filename: str, expected: str | None, allowed: set[str], out: Path) -> str:
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest not in allowed or (expected is not None and digest != expected):
        raise SystemExit(f"wheel hash mismatch for {filename}: got {digest}")
    (out / filename).write_bytes(data)
    return digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", action="append", default=[])
    parser.add_argument("--out", default=str(REPO / "dist" / "wheelhouse"))
    parser.add_argument("--platform", choices=["win_amd64", "linux", "macosx", "host"], default="win_amd64")
    parser.add_argument("--index-url", required=True, help="Approved PEP 503 simple index URL")
    parser.add_argument("--wheel", action="append", default=[], help="Locally built wheel to include and pin in the manifest")
    args = parser.parse_args(argv)
    parsed_index = urllib.parse.urlsplit(args.index_url)
    if parsed_index.scheme not in ("http", "https") or not parsed_index.netloc:
        raise SystemExit("--index-url must be an approved http(s) index URL")
    target_platform = host_platform() if args.platform == "host" else args.platform
    locks = [Path(p) for p in args.lock] or [REPO / "requirements-cli.lock", REPO / "src/comex_worker_cli/runtime_assets/requirements-worker.lock"]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, str]] = []
    seen: dict[str, dict[str, str]] = {}
    pages: dict[str, list[tuple[str, str, str | None]]] = {}
    for lock in locks:
        for name, version, allowed, marker in parse_lock(lock):
            if not marker_allows(marker, target_platform):
                continue
            if not allowed:
                raise SystemExit(f"no hash pinned for {name}=={version}")
            project = normalize_name(name)
            if project not in pages:
                page_url = args.index_url.rstrip("/") + "/" + project + "/"
                pages[project] = parse_simple_index(fetch_text(page_url), page_url)
            picked = [
                (filename, url, expected)
                for filename, url, expected in pages[project]
                if suitable(filename, target_platform) and (expected is None or expected in allowed)
            ]
            if not picked:
                raise SystemExit(f"no matching wheel+hash for {name}=={version} in {args.index_url}")
            for filename, url, expected in picked:
                if filename in seen:
                    if seen[filename]["sha256"] not in allowed:
                        raise SystemExit(f"conflicting lock hashes for {filename}")
                    continue
                digest = download_wheel(url, filename, expected, allowed, out)
                entry = {"file": filename, "sha256": digest, "name": name, "version": version}
                seen[filename] = entry
                manifest.append(entry)
    for extra in args.wheel:
        path = Path(extra)
        match = WHEEL_RE.match(path.name)
        if not path.is_file() or not match:
            raise SystemExit(f"not a wheel file: {extra}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if path.name in seen:
            if seen[path.name]["sha256"] != digest:
                raise SystemExit(f"conflicting wheel entry for {path.name}")
            continue
        shutil.copy2(path, out / path.name)
        entry = {"file": path.name, "sha256": digest, "name": normalize_name(match.group(1)), "version": match.group(2)}
        seen[path.name] = entry
        manifest.append(entry)
    (out / "manifest.json").write_text(json.dumps({"schema": 1, "platform": target_platform, "files": manifest}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wheelhouse ready: {len(seen)} files in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
