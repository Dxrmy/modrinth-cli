#!/usr/bin/env python3
"""
Modrinth CLI - The Ultimate Minecraft Mod & Modpack Command-Line Interface.

Highlights:
  - Search, discovery, tags, random picks, and dependency auto-resolution
  - Declarative modpack management (pack.toml + pack.lock)
  - Native .mrpack creation, unpacking, and importing
  - Multi-source mod fetching (Modrinth, CurseForge, GitHub Releases, local)
  - Parallel, resumable downloads with SHA512/SHA1 verification
  - In-place upgrades, installed-mod listing/removal, dependency trees
  - Authenticated write API: descriptions, projects, versions, gallery,
    notifications, follows, and Modrinth description syncing
  - Machine-readable JSON output mode (--json)
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:  # Python 3.11+
    import tomllib  # type: ignore
except Exception:  # pragma: no cover - older interpreters
    tomllib = None

__version__ = "2.0.0"

BASE_URL = os.environ.get("MODRINTH_API_BASE", "https://api.modrinth.com/v2")
CF_API_BASE = os.environ.get("CURSEFORGE_API_BASE", "https://api.curseforge.com/v1")
CONFIG_FILE = os.path.expanduser(os.environ.get("MODRINTH_CLI_CONFIG", "~/.modrinth-cli.json"))
DEFAULT_CACHE_DIR = os.path.expanduser(
    os.path.join(os.environ.get("LOCALAPPDATA", "~/.cache"), "modrinth-cli", "cache")
    if sys.platform == "win32"
    else os.environ.get("MODRINTH_CLI_CACHE", "~/.cache/modrinth-cli")
)
USER_AGENT = f"modrinth-cli/{__version__} (github.com/Dxrmy/modrinth-cli)"

JSON_OUTPUT = False
USE_CACHE = True
JOBS = 4
TIMEOUT = 30
MAX_RETRIES = 4

KNOWN_ALIASES = {
    "geo": "glowing-emissive-ores",
    "fa": "fresh-animations",
    "fa player": "fa-player-extension",
    "fa expressions": "just-expressions",
    "fa player expressions": "just-expressions",
    "fa emissive": "fresh-animations-emissive",
    "fa+player expressions": "just-expressions",
    "weskerson": "tools-and-utils",
    "weskersons 3d items": "tools-and-utils",
}

PLUGIN_LOADERS = {
    "paper", "purpur", "spigot", "bukkit", "folia", "velocity", "bungeecord",
    "waterfall", "sponge", "leaf", "pufferfish",
}
DATAPACK_LOADERS = {"datapack"}
LOADER_DIRS = {
    "mod": "mods",
    "plugin": "plugins",
    "datapack": "datapacks",
    "resourcepack": "resourcepacks",
    "shader": "shaderpacks",
    "modpack": "modpacks",
}
KNOWN_DIRS = set(LOADER_DIRS.values())


# ---------------------------------------------------------------------------
# Output & config helpers
# ---------------------------------------------------------------------------

def eprint(*args: Any, **kwargs: Any) -> None:
    kwargs.setdefault("file", sys.stderr)
    print(*args, **kwargs)


def emit_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def human_size(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0 or unit == "TB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{num} B"
        num /= 1024.0
    return f"{num} B"


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_config() -> Dict[str, Any]:
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def save_config(cfg: Dict[str, Any]) -> None:
    parent = os.path.dirname(CONFIG_FILE) or "."
    os.makedirs(parent, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=4)
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except Exception:
        pass


def get_token() -> Optional[str]:
    return os.environ.get("MODRINTH_TOKEN") or load_config().get("token")


def redact_token(token: Optional[str]) -> str:
    if not token:
        return "(none)"
    if len(token) < 10:
        return token[:2] + "***"
    return token[:6] + "..." + token[-4:]


def init_config() -> None:
    print("--- Modrinth CLI Configuration Setup ---")
    mc_version = input("Default Minecraft Version (e.g. 1.20.1) [blank to skip]: ").strip()
    loader = input("Default Mod Loader (e.g. fabric, forge, neoforge) [blank to skip]: ").strip()
    mc_dir = input("Default Destination/Minecraft Directory [blank to skip]: ").strip()
    cache_dir = input(f"Cache Directory [default: {DEFAULT_CACHE_DIR}]: ").strip() or DEFAULT_CACHE_DIR
    count = input(f"Parallel download jobs [default: {JOBS}]: ").strip()

    config = load_config()
    if mc_version:
        config["version"] = mc_version
    if loader:
        config["loader"] = loader
    if mc_dir:
        config["dest"] = os.path.abspath(os.path.expanduser(mc_dir))
    if cache_dir:
        config["cache_dir"] = os.path.abspath(os.path.expanduser(cache_dir))
    if count.isdigit():
        config["jobs"] = int(count)
    save_config(config)
    print(f"\nConfiguration saved to {CONFIG_FILE}!")


# ---------------------------------------------------------------------------
# HTTP, multipart, cache and downloads
# ---------------------------------------------------------------------------

def _http(url: str, method: str = "GET", headers: Optional[Dict[str, str]] = None,
          body: Optional[bytes] = None, timeout: int = TIMEOUT) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()
    except urllib.error.URLError as exc:
        raise ConnectionError(str(exc.reason if hasattr(exc, "reason") else exc)) from exc


def _api_url(endpoint: str, params: Optional[Dict[str, Any]] = None) -> str:
    url = endpoint if endpoint.startswith(("http://", "https://")) else f"{BASE_URL}{endpoint}"
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean, doseq=True)
    return url


def _request(endpoint: str, params: Optional[Dict[str, Any]] = None, method: str = "GET",
             data: Optional[Any] = None, headers: Optional[Dict[str, str]] = None,
             auth: bool = False, timeout: int = TIMEOUT, retries: int = MAX_RETRIES) -> Any:
    """Perform an API request. Returns parsed JSON ({} for 204), or None on failure."""
    url = _api_url(endpoint, params)
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    token = get_token()
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if headers:
        hdrs.update(headers)

    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"

    attempt = 0
    while True:
        try:
            status, resp_headers, raw = _http(url, method=method, headers=hdrs, body=body, timeout=timeout)
        except ConnectionError as exc:
            if attempt < retries:
                time.sleep(min(2 ** attempt, 10))
                attempt += 1
                continue
            if not JSON_OUTPUT:
                eprint(f"Network Error: {exc}")
            return None

        if status in (200, 201, 202):
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return raw.decode("utf-8", errors="replace")

        if status == 204:
            return {}

        if status == 404:
            return None

        if status == 429:
            reset = resp_headers.get("X-Ratelimit-Reset") or resp_headers.get("Retry-After") or "2"
            try:
                wait = int(float(reset))
            except Exception:
                wait = 2
            if attempt >= retries:
                if not JSON_OUTPUT:
                    eprint("Rate limited (429) and retry budget exhausted.")
                return None
            if not JSON_OUTPUT:
                eprint(f"Rate limited (429). Waiting {wait}s ({attempt + 1}/{retries})...")
            time.sleep(wait + 0.25)
            attempt += 1
            continue

        if 500 <= status < 600 and attempt < retries:
            time.sleep(min(2 ** attempt, 10))
            attempt += 1
            continue

        if not JSON_OUTPUT:
            text = raw.decode("utf-8", errors="replace").strip()
            hint = " (run 'modrinth auth login' for write/private endpoints)" if status in (401, 403) else ""
            eprint(f"HTTP {status}: {text or '(empty response)'}{hint}")
        return None


def _multipart(fields: Dict[str, Any], files: Sequence[Tuple[str, str, bytes, Optional[str]]]) -> Tuple[bytes, str]:
    boundary = "----modrinth-cli-" + uuid.uuid4().hex
    out = bytearray()
    for key, value in fields.items():
        if value is None:
            continue
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        out += str(value).encode("utf-8") + b"\r\n"
    for field, filename, content, content_type in files:
        ctype = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'.encode()
        out += f"Content-Type: {ctype}\r\n\r\n".encode()
        out += content + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _upload(endpoint: str, fields: Dict[str, Any],
            files: Sequence[Tuple[str, str, bytes, Optional[str]]] = (),
            method: str = "POST") -> Any:
    body, ctype = _multipart(fields, files)
    hdrs = {"User-Agent": USER_AGENT, "Content-Type": ctype, "Accept": "application/json"}
    token = get_token()
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    try:
        status, _, raw = _http(_api_url(endpoint), method=method, headers=hdrs, body=body, timeout=max(TIMEOUT, 120))
    except ConnectionError as exc:
        if not JSON_OUTPUT:
            eprint(f"Network Error: {exc}")
        return None
    if status in (200, 201, 202, 204):
        return json.loads(raw.decode()) if raw else {}
    if not JSON_OUTPUT:
        eprint(f"HTTP {status}: {raw.decode('utf-8', errors='replace').strip()}")
    return None


def get_file_hash(filepath: str, algorithm: str = "sha512") -> str:
    h = hashlib.sha512() if algorithm == "sha512" else hashlib.sha1()
    with open(filepath, "rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


class CacheManager:
    """Content-addressed disk cache for downloaded files."""

    def __init__(self, cache_dir: Optional[str] = None):
        cfg = load_config()
        self.cache_dir = os.path.abspath(os.path.expanduser(
            cache_dir or cfg.get("cache_dir") or DEFAULT_CACHE_DIR
        ))

    def _path(self, sha512_hash: str) -> str:
        return os.path.join(self.cache_dir, sha512_hash[:2], sha512_hash)

    def get(self, sha512_hash: Optional[str]) -> Optional[str]:
        if not USE_CACHE or not sha512_hash:
            return None
        path = self._path(sha512_hash)
        return path if os.path.exists(path) else None

    def put(self, sha512_hash: Optional[str], src: str) -> None:
        if not USE_CACHE or not sha512_hash or not os.path.exists(src):
            return
        path = self._path(sha512_hash)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.exists(path):
            try:
                shutil.copy2(src, path)
            except Exception:
                pass

    def status(self) -> Dict[str, Any]:
        total_size = 0
        total_files = 0
        if os.path.exists(self.cache_dir):
            for root, _, files in os.walk(self.cache_dir):
                for name in files:
                    try:
                        total_size += os.path.getsize(os.path.join(root, name))
                        total_files += 1
                    except OSError:
                        pass
        return {
            "cache_dir": self.cache_dir,
            "cached_files": total_files,
            "total_size_bytes": total_size,
            "total_size_mb": round(total_size / (1024 * 1024), 2),
        }

    def clear(self) -> int:
        count = 0
        if os.path.exists(self.cache_dir):
            for root, _, files in os.walk(self.cache_dir):
                for name in files:
                    try:
                        os.remove(os.path.join(root, name))
                        count += 1
                    except OSError:
                        pass
        return count


CACHE = CacheManager()


def download_file(url: str, dest_dir: str, filename: str,
                  expected_sha512: Optional[str] = None, expected_sha1: Optional[str] = None,
                  silent: bool = False, resume: bool = True) -> Optional[str]:
    os.makedirs(dest_dir, exist_ok=True)
    filepath = os.path.join(dest_dir, filename)

    def verified(path: str) -> bool:
        if expected_sha512:
            return get_file_hash(path, "sha512") == expected_sha512
        if expected_sha1:
            return get_file_hash(path, "sha1") == expected_sha1
        return True

    if os.path.exists(filepath) and verified(filepath):
        if not silent and not JSON_OUTPUT:
            print(f"File '{filename}' already exists and verified. Skipping.")
        CACHE.put(expected_sha512, filepath)
        return filepath

    cached = CACHE.get(expected_sha512)
    if cached:
        try:
            shutil.copy2(cached, filepath)
            if not silent and not JSON_OUTPUT:
                print(f"Retrieved '{filename}' from local cache.")
            return filepath
        except Exception:
            pass

    part = filepath + ".part"
    start = 0
    if resume and os.path.exists(part):
        start = os.path.getsize(part)
    elif os.path.exists(part):
        try:
            os.remove(part)
        except OSError:
            pass

    req_headers = {"User-Agent": USER_AGENT}
    if start:
        req_headers["Range"] = f"bytes={start}-"
    req = urllib.request.Request(url, headers=req_headers)

    if not silent and not JSON_OUTPUT:
        print(f"Downloading {filename}{' (resuming)' if start else ''}...")

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            status = getattr(resp, "status", 200)
            mode = "ab" if start and status == 206 else "wb"
            if mode == "wb":
                start = 0
            total = int(resp.headers.get("Content-Length") or 0) + start
            done = start
            last_print = 0.0
            with open(part, mode) as out:
                while chunk := resp.read(65536):
                    out.write(chunk)
                    done += len(chunk)
                    if not silent and not JSON_OUTPUT and total and sys.stderr.isatty():
                        now = time.time()
                        if now - last_print > 0.3:
                            pct = done * 100.0 / total
                            sys.stderr.write(f"\r  {filename}: {pct:5.1f}% ({human_size(done)}/{human_size(total)})")
                            sys.stderr.flush()
                            last_print = now
            if not silent and not JSON_OUTPUT and total and sys.stderr.isatty():
                sys.stderr.write("\r" + " " * 70 + "\r")
                sys.stderr.flush()
    except Exception as exc:
        if not silent and not JSON_OUTPUT:
            eprint(f"Failed to download {filename}: {exc}")
        return None

    if expected_sha512 and get_file_hash(part, "sha512") != expected_sha512:
        if not JSON_OUTPUT:
            eprint(f"ERROR: SHA512 hash mismatch for {filename}!")
        try:
            os.remove(part)
        except OSError:
            pass
        return None
    if not expected_sha512 and expected_sha1 and get_file_hash(part, "sha1") != expected_sha1:
        if not JSON_OUTPUT:
            eprint(f"ERROR: SHA1 hash mismatch for {filename}!")
        try:
            os.remove(part)
        except OSError:
            pass
        return None

    os.replace(part, filepath)
    CACHE.put(expected_sha512, filepath)
    if not silent and not JSON_OUTPUT:
        print(f"Successfully saved to {filepath}")
    return filepath


def download_items(items: Sequence[Dict[str, Any]], jobs: int = 1) -> List[Dict[str, Any]]:
    """Download a list of prepared items in parallel.

    Each item is {url, dest_dir, filename, sha512?, sha1?, silent?}.
    """
    results: List[Dict[str, Any]] = []

    def run(item: Dict[str, Any]) -> Dict[str, Any]:
        path = download_file(
            item["url"], item["dest_dir"], item["filename"],
            item.get("sha512"), item.get("sha1"),
            silent=item.get("silent", False),
        )
        return {
            "filename": item["filename"],
            "path": path,
            "ok": bool(path),
            "url": item["url"],
            "sha512": item.get("sha512"),
            "dest": item["dest_dir"],
        }

    if jobs <= 1 or len(items) <= 1:
        for item in items:
            results.append(run(item))
        return results

    with ThreadPoolExecutor(max_workers=max(1, min(jobs, 32))) as pool:
        futures = {pool.submit(run, item): item for item in items}
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as exc:
                item = futures[fut]
                results.append({"filename": item.get("filename"), "path": None, "ok": False, "error": str(exc)})
    return results


def get_primary_file(files: Sequence[Dict[str, Any]], file_name: Optional[str] = None,
                     file_index: Optional[int] = None) -> Optional[Dict[str, Any]]:
    if not files:
        return None
    if file_name:
        for item in files:
            if item.get("filename") == file_name:
                return item
        return None
    if file_index is not None:
        return files[file_index] if 0 <= file_index < len(files) else None
    for item in files:
        if item.get("primary"):
            return item
    return files[0]


# ---------------------------------------------------------------------------
# Routing, selection, search and read-only API
# ---------------------------------------------------------------------------

def detect_kind(project_type: str, loaders: Optional[Sequence[str]] = None) -> str:
    loaders = [str(x).lower() for x in (loaders or [])]
    if project_type == "mod":
        if "datapack" in loaders:
            return "datapack"
        if set(loaders) & PLUGIN_LOADERS:
            return "plugin"
    return project_type


def get_routed_dest(base_dest: Optional[str], project_type: str,
                    loaders: Optional[Sequence[str]] = None) -> str:
    base = base_dest or "."
    basename = os.path.basename(os.path.normpath(base)).lower()
    if basename in KNOWN_DIRS:
        return base
    kind = detect_kind(project_type, loaders)
    sub = LOADER_DIRS.get(kind, "mods")
    return os.path.join(base, sub)


def normalize_channel(channel: Optional[str]) -> Optional[str]:
    if not channel:
        return None
    channel = channel.lower()
    mapping = {"stable": "release", "release": "release", "beta": "beta", "alpha": "alpha"}
    if channel not in mapping:
        raise ValueError(f"Unknown release channel '{channel}' (use release, beta, or alpha)")
    return mapping[channel]


def select_version(versions: Sequence[Dict[str, Any]], version_id: Optional[str] = None,
                   version_number: Optional[str] = None, channel: Optional[str] = None,
                   game_version: Optional[str] = None, loader: Optional[str] = None,
                   prefer_release: bool = True) -> Optional[Dict[str, Any]]:
    candidates = list(versions)
    if version_id:
        candidates = [v for v in candidates if v.get("id") == version_id]
    if version_number:
        candidates = [v for v in candidates if v.get("version_number") == version_number]
    if game_version:
        candidates = [v for v in candidates if game_version in (v.get("game_versions") or [])]
    if loader:
        candidates = [v for v in candidates if loader in (v.get("loaders") or [])]
    wanted = normalize_channel(channel)
    if wanted:
        candidates = [v for v in candidates if v.get("version_type") == wanted]
    elif prefer_release:
        releases = [v for v in candidates if v.get("version_type") == "release"]
        if releases:
            candidates = releases
    return candidates[0] if candidates else None


def build_facets(project_type: Optional[str] = None, game_versions: Optional[Sequence[str]] = None,
                 loaders: Optional[Sequence[str]] = None, categories: Optional[Sequence[str]] = None,
                 author: Optional[str] = None, license_id: Optional[str] = None,
                 client_side: Optional[str] = None, server_side: Optional[str] = None,
                 open_source: Optional[bool] = None) -> List[List[str]]:
    facets: List[List[str]] = []
    if project_type:
        facets.append([f"project_type:{project_type}"])
    if game_versions:
        facets.append([f"versions:{v}" for v in game_versions])
    if loaders:
        facets.append([f"categories:{l}" for l in loaders])
    if categories:
        facets.append([f"categories:{c}" for c in categories])
    if author:
        facets.append([f"author:{author}"])
    if license_id:
        facets.append([f"license:{license_id}"])
    if client_side:
        facets.append([f"client_side:{client_side}"])
    if server_side:
        facets.append([f"server_side:{server_side}"])
    if open_source is not None:
        facets.append([f"open_source:{'true' if open_source else 'false'}"])
    return facets


def get_suggestion(query: str) -> Optional[str]:
    q_clean = query.replace("-", " ").replace("_", " ").replace("'", "")
    q_lower = q_clean.lower()
    for alias, slug in KNOWN_ALIASES.items():
        if alias in q_lower or q_lower.startswith(alias):
            return slug
    data = _request("/search", {"query": q_clean, "limit": 1})
    if data and data.get("hits"):
        return data["hits"][0]["slug"]
    return None


def suggest_mods(query: str) -> None:
    q_clean = query.replace("-", " ").replace("_", " ").replace("'", "")
    q_lower = q_clean.lower()
    for alias, slug in KNOWN_ALIASES.items():
        if alias in q_lower or q_lower.startswith(alias):
            print(f"\nDid you mean: '{slug}' (Alias for '{alias}')")
            return
    data = _request("/search", {"query": q_clean, "limit": 3})
    if data and data.get("hits"):
        print("\nDid you mean one of these?")
        for hit in data["hits"]:
            print(f"  - {hit['slug']} ({hit['title']})")


def search_projects(query: str, project_type: Optional[str], game_versions: Optional[List[str]],
                    loaders: Optional[List[str]], categories: Optional[List[str]], limit: int, offset: int,
                    index: str = "relevance", author: Optional[str] = None,
                    license_id: Optional[str] = None, client_side: Optional[str] = None,
                    server_side: Optional[str] = None, open_source: Optional[bool] = None,
                    open_browser: bool = False) -> List[Dict[str, Any]]:
    facets = build_facets(project_type, game_versions, loaders, categories, author,
                          license_id, client_side, server_side, open_source)
    params: Dict[str, Any] = {"query": query, "limit": limit, "offset": offset, "index": index}
    if facets:
        params["facets"] = json.dumps(facets)

    if open_browser:
        url = "https://modrinth.com/" + (f"{project_type}s" if project_type else "mods")
        url += "?q=" + urllib.parse.quote(query)
        webbrowser.open(url)
        return []

    data = _request("/search", params) or {"total_hits": 0, "hits": []}
    hits = data.get("hits", [])
    if JSON_OUTPUT:
        emit_json(data)
        return hits

    print(f"Found {data.get('total_hits', 0)} results. Showing {len(hits)} results (Offset: {offset}):")
    print("-" * 75)
    for hit in hits:
        cats = ", ".join(hit.get("display_categories", []))
        versions = hit.get("versions", [])
        v_str = ", ".join(versions[:5]) + (f" ... +{len(versions) - 5} more" if len(versions) > 5 else "")
        print(f"[{hit['project_type'].upper()}] {hit['title']} ({hit['slug']})")
        print(f"Description: {hit['description']}")
        print(f"Author: {hit['author']} | Downloads: {hit['downloads']:,} | Followers: {hit['follows']:,}")
        print(f"Categories:  {cats}")
        print(f"Versions:    {v_str}")
        print(f"Client/Server: {hit.get('client_side', 'unknown')} / {hit.get('server_side', 'unknown')}")
        print("-" * 75)
    return hits


def list_tags(kind: str) -> List[Dict[str, Any]]:
    data = _request(f"/tag/{kind}") or []
    if JSON_OUTPUT:
        emit_json(data)
        return data
    for item in data:
        name = item.get("name")
        if item.get("project_type"):
            print(f"{item.get('header', kind) if 'header' in item else ''}{name} ({item['project_type']})")
        else:
            print(name)
    return data


def random_project(project_type: Optional[str] = None, game_versions: Optional[List[str]] = None,
                   loaders: Optional[List[str]] = None, categories: Optional[List[str]] = None,
                   author: Optional[str] = None) -> Optional[Dict[str, Any]]:
    facets = build_facets(project_type, game_versions, loaders, categories, author)
    params = {"facets": json.dumps(facets)} if facets else None
    project = _request("/random", params)
    if not project:
        return None
    if JSON_OUTPUT:
        emit_json(project)
    else:
        print(f"[{project.get('project_type', 'project').upper()}] {project.get('title')} ({project.get('slug')})")
        print(project.get("description", ""))
        print(f"https://modrinth.com/{project.get('project_type', 'mod')}/{project.get('slug')}")
    return project


def project_info(slug: str, get_property: Optional[str] = None) -> Dict[str, Any]:
    project = _request(f"/project/{slug}")
    if not project:
        if JSON_OUTPUT:
            emit_json({"error": f"Project '{slug}' not found"})
        else:
            eprint(f"Error: Project '{slug}' not found.")
            suggest_mods(slug)
        raise SystemExit(1)

    if get_property:
        value = project.get(get_property)
        if JSON_OUTPUT:
            emit_json({get_property: value})
        else:
            print(value if value is not None else "")
        return project

    if JSON_OUTPUT:
        emit_json(project)
        return project

    print(f"\n[{project['project_type'].upper()}] {project['title']} ({project['slug']})")
    print(f"ID: {project['id']} | Status: {project['status']} | Updated: {project.get('updated', '')[:10]}")
    print(f"Downloads: {project.get('downloads', 0):,} | Followers: {project.get('followers', 0):,}")
    print(f"License: {project.get('license', {}).get('name', 'Unknown')}")
    print(f"Client: {project.get('client_side', 'unknown')} | Server: {project.get('server_side', 'unknown')}")
    for key, label in (("source_url", "Source"), ("issues_url", "Issues"), ("wiki_url", "Wiki"),
                       ("discord_url", "Discord")):
        if project.get(key):
            print(f"{label + ':':8} {project[key]}")
    print("-" * 75)
    print(project.get("description", "No description provided."))
    print("-" * 75)
    return project


def show_changelog(slug: str, count: int = 1, target_version: Optional[str] = None,
                   game_version: Optional[str] = None) -> List[Dict[str, Any]]:
    project = _request(f"/project/{slug}")
    if not project:
        eprint(f"Error: Project '{slug}' not found.")
        raise SystemExit(1)

    params = {"game_versions": json.dumps([game_version])} if game_version else None
    versions = _request(f"/project/{slug}/version", params) or []
    if not versions:
        eprint(f"No versions found for '{slug}'.")
        raise SystemExit(1)

    if target_version:
        filtered = [v for v in versions
                    if v.get("version_number") == target_version or v.get("id") == target_version]
        if not filtered:
            eprint(f"Error: version '{target_version}' not found for '{slug}'.")
            raise SystemExit(1)
        versions = filtered

    selected = versions[:max(1, count)]
    if JSON_OUTPUT:
        emit_json([{
            "version_number": v.get("version_number"),
            "name": v.get("name"),
            "date_published": v.get("date_published"),
            "version_type": v.get("version_type"),
            "changelog": v.get("changelog", ""),
        } for v in selected])
        return selected

    print(f"\nChangelogs for {project['title']} ({project['slug']}):\n" + "=" * 75)
    for version in selected:
        print(f"Version: {version.get('version_number')} ({version.get('name')}) - "
              f"Released: {version.get('date_published', '')[:10]}")
        print(f"Loaders: {', '.join(version.get('loaders', []))} | "
              f"MC: {', '.join(version.get('game_versions', []))}")
        print("-" * 75)
        changelog = (version.get("changelog") or "").strip()
        print(changelog if changelog else "(No changelog provided for this release)")
        print("=" * 75 + "\n")
    return selected


def list_versions(slug: str, game_versions: Optional[List[str]] = None, loaders: Optional[List[str]] = None,
                  channel: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {}
    if game_versions:
        params["game_versions"] = json.dumps(game_versions)
    if loaders:
        params["loaders"] = json.dumps(loaders)
    versions = _request(f"/project/{slug}/version", params) or []
    if channel:
        wanted = normalize_channel(channel)
        versions = [v for v in versions if v.get("version_type") == wanted]
    selected = versions[:max(0, limit)]
    if JSON_OUTPUT:
        emit_json(selected)
        return selected

    if not selected:
        print(f"No versions found for '{slug}'.")
        return selected
    print(f"\nVersions for {slug} ({len(selected)} shown):")
    for version in selected:
        files = version.get("files", [])
        primary = get_primary_file(files)
        print(f"- {version.get('version_number')} [{version.get('version_type')}] "
              f"{version.get('name')} ({version.get('id')})")
        print(f"  MC: {', '.join(version.get('game_versions', []))} | "
              f"Loaders: {', '.join(version.get('loaders', []))}")
        if primary:
            print(f"  File: {primary.get('filename')} ({human_size(primary.get('size', 0))})")
    return selected


def inspect_target(target_type: str, identifier: str) -> Any:
    if target_type == "project":
        data = _request(f"/project/{identifier}")
    elif target_type == "version":
        data = _request(f"/version/{identifier}")
    elif target_type == "user":
        data = _request(f"/user/{identifier}")
        if data:
            data["projects"] = _request(f"/user/{identifier}/projects") or []
    else:
        data = None

    if not data:
        if JSON_OUTPUT:
            emit_json({"error": f"{target_type.title()} '{identifier}' not found"})
        else:
            eprint(f"Error: {target_type.title()} '{identifier}' not found.")
        raise SystemExit(1)

    if JSON_OUTPUT:
        emit_json(data)
    else:
        print(f"\n--- Technical Inspection: {target_type.upper()} ({identifier}) ---")
        print(json.dumps(data, indent=2))
    return data


def bulk_projects(ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]
        data = _request("/projects", {"ids": json.dumps(chunk)}) or []
        for project in data:
            result[project["id"]] = project
    return result


# === PART2 ===


# ---------------------------------------------------------------------------
# Downloads, upgrades, installed mods, dependency trees
# ---------------------------------------------------------------------------

def _side_allowed(project: Dict[str, Any], side: Optional[str]) -> Tuple[bool, str]:
    if side not in ("client", "server"):
        return True, ""
    value = project.get(f"{side}_side", "required")
    if value == "unsupported":
        return False, f"'{project.get('title', project.get('slug'))}' does not support the {side} side"
    return True, ""


def _resolve_download(slug: str, dest_dir: Optional[str], game_version: Optional[str],
                      loader: Optional[str], version_id: Optional[str],
                      version_number: Optional[str], channel: Optional[str],
                      file_name: Optional[str], file_index: Optional[int],
                      side: Optional[str], auto_resolve: bool) -> Tuple[Optional[Dict[str, Any]], List[str], List[str]]:
    """Resolve one project into a download item plus required dependency project IDs."""
    errors: List[str] = []
    project = _request(f"/project/{slug}")
    if not project:
        suggestion = get_suggestion(slug)
        if suggestion and suggestion != slug:
            project = _request(f"/project/{suggestion}")
            slug = suggestion
        if not project:
            return None, [], [f"Project '{slug}' not found"]

    allowed, reason = _side_allowed(project, side)
    if not allowed:
        return None, [], [reason]

    if version_id:
        selected = _request(f"/version/{version_id}")
        if not selected:
            return None, [], [f"Version '{version_id}' not found"]
        if selected.get("project_id") and project.get("id") and selected["project_id"] != project["id"]:
            return None, [], [f"Version '{version_id}' does not belong to '{slug}'"]
    else:
        params: Dict[str, Any] = {}
        if loader:
            params["loaders"] = json.dumps([loader])
        if game_version:
            params["game_versions"] = json.dumps([game_version])
        versions = _request(f"/project/{project.get('id', slug)}/version", params) or []
        selected = select_version(versions, version_number=version_number, channel=channel,
                                  game_version=game_version, loader=loader)
        if not selected:
            return None, [], [
                f"No compatible version for '{slug}' (MC: {game_version or 'any'}, "
                f"loader: {loader or 'any'}, channel: {channel or 'release-first'})"
            ]

    primary = get_primary_file(selected.get("files", []), file_name, file_index)
    if not primary:
        detail = f" (requested file '{file_name}')" if file_name else ""
        return None, [], [f"No downloadable file in {slug} {selected.get('version_number')}{detail}"]

    loaders = selected.get("loaders", [])
    kind = detect_kind(project.get("project_type", "mod"), loaders)
    routed = get_routed_dest(dest_dir, project.get("project_type", "mod"), loaders)
    dep_ids = [d.get("project_id") for d in selected.get("dependencies", [])
               if d.get("dependency_type") == "required" and d.get("project_id")]

    item = {
        "url": primary["url"],
        "dest_dir": routed,
        "filename": primary["filename"],
        "sha512": primary.get("hashes", {}).get("sha512"),
        "sha1": primary.get("hashes", {}).get("sha1"),
        "project_id": project.get("id"),
        "project_slug": project.get("slug", slug),
        "title": project.get("title", slug),
        "version_id": selected.get("id"),
        "version_number": selected.get("version_number"),
        "project_type": project.get("project_type", "mod"),
        "kind": kind,
        "loaders": loaders,
        "game_versions": selected.get("game_versions", []),
        "size": primary.get("size", 0),
        "dependencies": dep_ids,
        "auto_resolve": auto_resolve,
    }
    if not JSON_OUTPUT:
        print(f"Selected: {item['title']} v{item['version_number']} ({item['filename']})")
        if dep_ids and not auto_resolve:
            print(f"Notice: '{item['project_slug']}' requires: {', '.join(dep_ids)} (use -R to download)")
    return item, dep_ids, errors


def download_project(slugs: Sequence[str], dest_dir: Optional[str] = None, version: Optional[str] = None,
                     loader: Optional[str] = None, auto_resolve: bool = False,
                     version_id: Optional[str] = None, version_number: Optional[str] = None,
                     channel: Optional[str] = None, file_name: Optional[str] = None,
                     file_index: Optional[int] = None, jobs: int = 1,
                     side: Optional[str] = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    seen: Set[str] = set()
    queue: List[Tuple[str, Optional[str]]] = [(slug, version_id) for slug in slugs]
    if len(slugs) > 1 and version_id:
        queue = [(slug, None) for slug in slugs]

    while queue:
        slug, vid = queue.pop(0)
        item, deps, errs = _resolve_download(slug, dest_dir, version, loader, vid, version_number,
                                             channel, file_name, file_index, side, auto_resolve)
        errors.extend(errs)
        if not item:
            continue
        key = item.get("project_id") or item["project_slug"]
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if auto_resolve:
            for dep in deps:
                if dep not in seen and not any(q[0] == dep for q in queue):
                    gv = (item["game_versions"] or [version])[0]
                    ld = (item["loaders"] or [loader])[0]
                    queue.append((dep, None))

    if not items:
        if JSON_OUTPUT:
            emit_json({"ok": False, "errors": errors, "downloads": []})
        for err in errors:
            eprint(f"Error: {err}")
        return []

    for item in items:
        item.pop("auto_resolve", None)
    results = download_items(items, jobs=jobs)
    merged = []
    by_name = {r["filename"]: r for r in results}
    for item in items:
        result = by_name.get(item["filename"], {"ok": False})
        merged.append({**item, "ok": result.get("ok", False), "path": result.get("path")})

    if JSON_OUTPUT:
        emit_json({"ok": all(m["ok"] for m in merged), "errors": errors, "downloads": merged})
    else:
        ok = sum(1 for m in merged if m["ok"])
        print(f"\nDownloaded {ok}/{len(merged)} file(s) to {dest_dir or '.'}.")
        for err in errors:
            eprint(f"Error: {err}")
    return merged


def download_by_version(version_id: str, dest_dir: Optional[str] = None,
                        auto_resolve: bool = False, jobs: int = 1) -> List[Dict[str, Any]]:
    version = _request(f"/version/{version_id}")
    if not version:
        eprint(f"Error: Version '{version_id}' not found.")
        return []
    project = _request(f"/project/{version['project_id']}") or {}
    return download_project([project.get("slug") or version["project_id"]], dest_dir,
                            auto_resolve=auto_resolve, version_id=version_id, jobs=jobs)


def scan_directory(directory: str) -> List[Dict[str, Any]]:
    if not os.path.isdir(directory):
        eprint(f"Error: Directory '{directory}' does not exist.")
        return []

    file_map: Dict[str, str] = {}
    hashes: List[str] = []
    for root, _, files in os.walk(directory):
        for name in files:
            if name.endswith((".jar", ".zip", ".mrpack")):
                path = os.path.join(root, name)
                digest = get_file_hash(path, "sha512")
                hashes.append(digest)
                file_map[digest] = path

    if not hashes:
        if JSON_OUTPUT:
            emit_json([])
        else:
            print("No mod/pack archives found in directory.")
        return []

    versions = _request("/version_files", method="POST",
                        data={"hashes": hashes, "algorithm": "sha512"}) or {}
    results = []
    for digest, version in versions.items():
        path = file_map.get(digest)
        if not path:
            continue
        results.append({
            "filepath": path,
            "filename": os.path.basename(path),
            "project_id": version.get("project_id"),
            "version_id": version.get("id"),
            "version_number": version.get("version_number"),
            "name": version.get("name"),
            "loaders": version.get("loaders", []),
            "game_versions": version.get("game_versions", []),
            "dependencies": version.get("dependencies", []),
            "sha512": digest,
        })

    if JSON_OUTPUT:
        emit_json(results)
    else:
        print(f"\nScanned {len(hashes)} files. Identified {len(results)} Modrinth projects:\n" + "-" * 75)
        for result in results:
            print(f"File:     {result['filename']}")
            print(f"Project:  {result['project_id']} | Version: {result['version_number']}")
            print(f"Loaders:  {', '.join(result['loaders'])} | MC: {', '.join(result['game_versions'])}")
            print("-" * 75)
    return results


def list_installed(directory: str) -> List[Dict[str, Any]]:
    results = scan_directory(directory)
    projects = bulk_projects([r["project_id"] for r in results if r.get("project_id")]) if results else {}
    for result in results:
        project = projects.get(result.get("project_id"), {})
        result["title"] = project.get("title", "unknown")
        result["slug"] = project.get("slug", "")
    if JSON_OUTPUT:
        emit_json(results)
    else:
        if not results:
            return results
        print(f"{'FILE':40} {'PROJECT':24} {'VERSION':16} MC")
        print("-" * 100)
        for result in results:
            name = result.get("slug") or result.get("project_id") or "unknown"
            print(f"{result['filename'][:40]:40} {name[:24]:24} "
                  f"{str(result.get('version_number'))[:16]:16} "
                  f"{','.join(result.get('game_versions', [])[:2])}")
    return results


def remove_installed(directory: str, target: str, yes: bool = False,
                     all_matches: bool = False) -> List[str]:
    results = list_installed(directory)
    projects = bulk_projects([r["project_id"] for r in results if r.get("project_id")]) if results else {}
    matches = []
    for result in results:
        project = projects.get(result.get("project_id"), {})
        haystack = {
            result["filepath"], result["filename"], result.get("project_id", ""),
            result.get("version_id", ""), result.get("version_number", ""),
            project.get("slug", ""), project.get("title", ""),
        }
        if target in {str(x) for x in haystack}:
            matches.append(result)

    if not matches:
        eprint(f"No installed mod matches '{target}'.")
        if JSON_OUTPUT:
            emit_json({"removed": [], "error": "no match"})
        return []

    if len(matches) > 1 and not all_matches:
        eprint(f"'{target}' matches {len(matches)} files; pass --all or a filename:")
        for match in matches:
            eprint(f"  {match['filename']}")
        return []

    if not yes and sys.stdin.isatty():
        answer = input(f"Delete {len(matches)} file(s)? [y/N]: ").strip().lower()
        if answer != "y":
            print("Cancelled.")
            return []

    removed = []
    for match in matches:
        try:
            os.remove(match["filepath"])
            removed.append(match["filepath"])
            if not JSON_OUTPUT:
                print(f"Removed {match['filepath']}")
        except OSError as exc:
            eprint(f"Could not remove {match['filepath']}: {exc}")
    if JSON_OUTPUT:
        emit_json({"removed": removed})
    return removed


def upgrade_single_file(filepath: str, game_version: Optional[str] = None, loader: Optional[str] = None,
                        auto_confirm: bool = False, channel: Optional[str] = None) -> Dict[str, Any]:
    result: Dict[str, Any] = {"file": filepath, "updated": False, "ok": False}
    if not os.path.isfile(filepath):
        eprint(f"Error: File '{filepath}' not found.")
        return result

    sha512 = get_file_hash(filepath, "sha512")
    data = _request("/version_files", method="POST", data={"hashes": [sha512], "algorithm": "sha512"})
    current = (data or {}).get(sha512)
    if not current:
        sha1 = get_file_hash(filepath, "sha1")
        current = _request(f"/version_file/{sha1}", {"algorithm": "sha1"})
    if not current:
        eprint(f"Could not identify '{filepath}' on Modrinth.")
        return result

    project_id = current.get("project_id")
    gv = game_version or (current.get("game_versions") or [None])[0]
    ld = loader or (current.get("loaders") or [None])[0]
    params: Dict[str, Any] = {}
    if ld:
        params["loaders"] = json.dumps([ld])
    if gv:
        params["game_versions"] = json.dumps([gv])
    versions = _request(f"/project/{project_id}/version", params) or []
    latest = select_version(versions, channel=channel)
    if not latest:
        eprint(f"No compatible updates for '{os.path.basename(filepath)}'.")
        return result

    result.update({
        "project_id": project_id,
        "current_version": current.get("version_number"),
        "latest_version": latest.get("version_number"),
        "latest_version_id": latest.get("id"),
    })
    if latest.get("id") == current.get("id"):
        if not JSON_OUTPUT:
            print(f"'{os.path.basename(filepath)}' is already up-to-date ({latest.get('version_number')}).")
        result["ok"] = True
        return result

    primary = get_primary_file(latest.get("files", []))
    if not primary:
        eprint("Error: latest version has no downloadable file.")
        return result

    if not JSON_OUTPUT:
        print(f"\nUpdate available for {os.path.basename(filepath)}:")
        print(f"  Current: v{current.get('version_number', current.get('name'))}")
        print(f"  Target:  v{latest.get('version_number')} ({primary['filename']})")
    result["target_file"] = primary["filename"]

    if not auto_confirm and not JSON_OUTPUT:
        answer = input("Proceed with in-place upgrade? [Y/n]: ").strip().lower()
        if answer and answer != "y":
            print("Upgrade cancelled.")
            return result

    saved = download_file(primary["url"], os.path.dirname(filepath) or ".", primary["filename"],
                          primary.get("hashes", {}).get("sha512"),
                          primary.get("hashes", {}).get("sha1"))
    if not saved:
        return result
    if os.path.abspath(filepath) != os.path.abspath(saved):
        try:
            os.remove(filepath)
        except OSError as exc:
            eprint(f"Warning: could not remove old file: {exc}")
    result.update({"ok": True, "updated": True, "path": saved})
    if not JSON_OUTPUT:
        print(f"Successfully upgraded to {primary['filename']}.")
    return result


def upgrade_all_in_directory(directory: str, game_version: Optional[str] = None,
                             loader: Optional[str] = None, auto_confirm: bool = False,
                             channel: Optional[str] = None) -> List[Dict[str, Any]]:
    if not os.path.isdir(directory):
        eprint(f"Error: Directory '{directory}' does not exist.")
        return []
    jars = [os.path.join(directory, name) for name in sorted(os.listdir(directory))
            if name.endswith(".jar")]
    if not jars:
        if JSON_OUTPUT:
            emit_json([])
        else:
            print("No .jar files found.")
        return []

    results = [upgrade_single_file(path, game_version, loader, auto_confirm, channel) for path in jars]
    if JSON_OUTPUT:
        emit_json(results)
    else:
        updated = sum(1 for r in results if r.get("updated"))
        print(f"\nUpgrade complete ({updated} updated, {len(results)} checked).")
    return results


def dependency_tree(slug: str, game_version: Optional[str] = None, loader: Optional[str] = None,
                    version_id: Optional[str] = None, channel: Optional[str] = None,
                    max_depth: int = 5) -> List[Dict[str, Any]]:
    nodes: List[Dict[str, Any]] = []
    seen: Set[str] = set()

    def walk(identifier: str, depth: int, via: Optional[str]) -> None:
        if depth > max_depth:
            return
        project = _request(f"/project/{identifier}")
        if not project:
            nodes.append({"depth": depth, "project": identifier, "error": "not found", "via": via})
            return
        if version_id and depth == 0:
            selected = _request(f"/version/{version_id}")
        else:
            params: Dict[str, Any] = {}
            if loader:
                params["loaders"] = json.dumps([loader])
            if game_version:
                params["game_versions"] = json.dumps([game_version])
            versions = _request(f"/project/{project['id']}/version", params) or []
            selected = select_version(versions, channel=channel)
        if not selected:
            nodes.append({"depth": depth, "project": project.get("slug", identifier),
                          "title": project.get("title"), "error": "no compatible version", "via": via})
            return
        key = f"{project['id']}:{selected.get('id')}"
        if key in seen:
            nodes.append({"depth": depth, "project": project.get("slug", identifier),
                          "title": project.get("title"), "version": selected.get("version_number"),
                          "circular": True, "via": via})
            return
        seen.add(key)
        nodes.append({
            "depth": depth,
            "project": project.get("slug", identifier),
            "id": project.get("id"),
            "title": project.get("title"),
            "version": selected.get("version_number"),
            "version_id": selected.get("id"),
            "dependency_type": "required" if depth else "root",
            "via": via,
        })
        for dep in selected.get("dependencies", []):
            if dep.get("project_id"):
                walk(dep["project_id"], depth + 1,
                     f"{project.get('slug', identifier)} ({dep.get('dependency_type', 'required')})")

    walk(slug, 0, None)
    if JSON_OUTPUT:
        emit_json(nodes)
    else:
        for node in nodes:
            indent = "  " * node["depth"]
            if node.get("error"):
                print(f"{indent}- {node.get('project')} [{node['error']}]")
            else:
                suffix = " (circular)" if node.get("circular") else ""
                print(f"{indent}- {node.get('title')} ({node.get('project')}) "
                      f"v{node.get('version')}{suffix}")
    return nodes


def why_installed(directory: str, target: str) -> List[Dict[str, Any]]:
    results = scan_directory(directory)
    if not results:
        return []
    targets = bulk_projects([r["project_id"] for r in results if r.get("project_id")])
    wanted_ids = {pid for pid, p in targets.items()
                  if target in (pid, p.get("slug"), p.get("title"))}
    for result in results:
        if target in (result["filename"], result.get("version_id"), result.get("version_number")):
            wanted_ids.add(result.get("project_id"))
    if not wanted_ids:
        if JSON_OUTPUT:
            emit_json([])
        else:
            print(f"Installed project '{target}' not found.")
        return []

    matches = []
    for result in results:
        for dep in result.get("dependencies", []):
            if dep.get("project_id") in wanted_ids and dep.get("dependency_type") == "required":
                project = targets.get(result.get("project_id"), {})
                matches.append({
                    "dependent": project.get("slug") or result.get("project_id"),
                    "filename": result["filename"],
                    "version": result.get("version_number"),
                })
    if JSON_OUTPUT:
        emit_json(matches)
    elif matches:
        for match in matches:
            print(f"{match['dependent']} ({match['filename']}) requires {target} "
                  f"[{match['version']}]")
    else:
        print(f"Nothing installed requires '{target}'.")
    return matches


def doctor(dest: Optional[str] = None) -> List[Dict[str, Any]]:
    import contextlib
    import io

    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, level: str = "ok") -> None:
        lvl = level if level != "ok" else ("ok" if ok else "error")
        checks.append({"name": name, "ok": ok, "level": lvl, "detail": detail})

    add("python", sys.version_info >= (3, 9), sys.version.split()[0],
        "error" if sys.version_info < (3, 9) else "ok")
    add("stdlib_toml", tomllib is not None,
        "tomllib available" if tomllib else "fallback parser in use",
        "ok" if tomllib else "warn")

    cfg = load_config()
    add("config", True, CONFIG_FILE)
    token = get_token()
    if token:
        user = _request("/user", auth=True)
        add("auth", bool(user), f"authenticated as {user.get('username')}" if user
            else "token rejected", "ok" if user else "error")
    else:
        add("auth", True, "no token (public commands only)", "warn")

    api = _request("/tag/loader")
    add("api", bool(api), "Modrinth API reachable" if api else "API unreachable",
        "ok" if api else "error")

    cache_ok = True
    try:
        os.makedirs(CACHE.cache_dir, exist_ok=True)
        probe = os.path.join(CACHE.cache_dir, ".write-test")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.remove(probe)
    except OSError as exc:
        cache_ok = False
        add("cache", False, f"{CACHE.cache_dir}: {exc}", "error")
    if cache_ok:
        add("cache", True, f"{CACHE.cache_dir} (writable)")

    java = shutil.which("java")
    add("java", bool(java), java or "java not on PATH", "ok" if java else "warn")

    target = dest or cfg.get("dest")
    if target:
        ok = os.path.isdir(target) and os.access(target, os.W_OK)
        add("destination", ok, f"{target} ({'writable' if ok else 'missing/read-only'})",
            "ok" if ok else "warn")
        if os.path.isdir(target):
            info = detect_instance(target)
            add("instance", True, info["kind"])

            parts: List[str] = []
            corrupt: List[str] = []
            file_map: Dict[str, str] = {}
            for root, _, files in os.walk(target):
                for name in files:
                    path = os.path.join(root, name)
                    if name.endswith(".part"):
                        parts.append(name)
                    elif name.endswith((".jar", ".zip", ".mrpack")):
                        if not zipfile.is_zipfile(path):
                            corrupt.append(name)
                        else:
                            file_map[get_file_hash(path, "sha512")] = path

            if parts:
                add("part_files", False, f"{len(parts)} stale .part file(s)", "warn")
            if corrupt:
                add("archives", False, f"{len(corrupt)} corrupt archive(s): {', '.join(corrupt[:3])}", "error")
            elif file_map:
                add("archives", True, f"{len(file_map)} valid archive(s)")

            if file_map and api:
                versions = _request("/version_files", method="POST",
                                    data={"hashes": list(file_map), "algorithm": "sha512"}) or {}
                by_proj: Dict[str, List[str]] = {}
                for digest, ver in versions.items():
                    pid = ver.get("project_id")
                    if pid:
                        by_proj.setdefault(pid, []).append(os.path.basename(file_map[digest]))
                dups = [f"{pid} ({', '.join(fs)})" for pid, fs in by_proj.items() if len(fs) > 1]
                add("duplicates", not dups, f"{len(dups)} duplicate project(s): {dups[0]}" if dups else "none",
                    "warn" if dups else "ok")

                installed_ids = set(by_proj)
                missing_deps = sorted({
                    d["project_id"]
                    for ver in versions.values()
                    for d in ver.get("dependencies", [])
                    if d.get("dependency_type") == "required" and d.get("project_id")
                    and d["project_id"] not in installed_ids
                })
                add("dependencies", not missing_deps,
                    f"{len(missing_deps)} missing required dep(s): {', '.join(missing_deps[:3])}"
                    if missing_deps else "all required deps present",
                    "warn" if missing_deps else "ok")

                side = "server" if info["kind"] in ("server", "proxy") else (
                    "client" if info["kind"] == "client" else None)
                if side and installed_ids:
                    projs = bulk_projects(list(installed_ids))
                    wrong = [p.get("slug") or pid for pid, p in projs.items()
                             if p.get(f"{side}_side") == "unsupported"]
                    add("sides", not wrong,
                        f"{len(wrong)} unsupported on {side}: {', '.join(wrong[:3])}"
                        if wrong else f"all compatible with {side}",
                        "warn" if wrong else "ok")
    else:
        add("destination", True, "not configured", "warn")

    jobs = int(cfg.get("jobs", JOBS) or JOBS)
    add("jobs", 1 <= jobs <= 32, str(jobs), "ok" if 1 <= jobs <= 32 else "warn")

    pack_path = (os.path.join(target, "pack.toml")
                 if target and os.path.isfile(os.path.join(target, "pack.toml"))
                 else ("pack.toml" if os.path.isfile("pack.toml") else None))
    if pack_path:
        with contextlib.redirect_stdout(io.StringIO()):
            issues = PackManager(pack_path).validate(offline=True)
        errs = [i for i in issues if i["level"] == "error"]
        warns = [i for i in issues if i["level"] == "warn"]
        if errs:
            add("pack", False, f"{pack_path}: {len(errs)} error(s) ({errs[0]['message']})", "error")
        elif warns:
            add("pack", True, f"{pack_path}: {len(warns)} warning(s) ({warns[0]['message']})", "warn")
        else:
            add("pack", True, f"{pack_path} (valid)")
    else:
        add("pack", True, "no pack.toml found")

    if JSON_OUTPUT:
        emit_json(checks)
    else:
        for check in checks:
            icon = check["level"].upper() if check["level"] != "ok" else "OK"
            print(f"[{icon:5}] {check['name']:12} {check['detail']}")
    return checks


def unpack_mrpack(filepath: str, dest_dir: Optional[str] = None) -> bool:
    return unpack_pack(filepath, dest_dir, None)


# === PART3 ===


# ---------------------------------------------------------------------------
# Static instance detection (client / server / proxy / placeholder)
# ---------------------------------------------------------------------------

INSTANCE_MARKER = ".modrinth-cli-instance.json"

CLIENT_MARKERS = {
    "options.txt": 3, "launcher_profiles.json": 3, "launcher_accounts.json": 2,
    "saves": 2, "versions": 2, "assets": 2, "libraries": 1,
    "resourcepacks": 1, "shaderpacks": 1, "servers.dat": 1,
}
SERVER_MARKERS = {
    "server.properties": 3, "eula.txt": 3, "world": 2, "plugins": 2,
    "ops.json": 1, "whitelist.json": 1, "banned-ips.json": 1,
    "banned-players.json": 1, "usercache.json": 1,
    "server.jar": 2, "paper.jar": 2, "purpur.jar": 2,
    "paper-global.yml": 3, "spigot.yml": 2, "bukkit.yml": 2,
    "fabric-server-launch.jar": 2,
}
PROXY_MARKERS = {
    "velocity.toml": 4, "waterfall.yml": 3, "bungeecord.yml": 3,
    "forwarding.secret": 2, "config.yml": 1,
}
AMBIGUOUS_DIRS = {"mods", "config", "logs", "crash-reports"}


def _has(directory: str, name: str) -> bool:
    return os.path.exists(os.path.join(directory, name))


def detect_instance(directory: str) -> Dict[str, Any]:
    """Classify a Minecraft directory statically, without launching anything."""
    path = os.path.abspath(os.path.expanduser(directory or "."))
    info: Dict[str, Any] = {
        "path": path,
        "exists": os.path.isdir(path),
        "kind": "missing" if not os.path.isdir(path) else "unknown",
        "placeholder": False,
        "loader": None,
        "name": None,
        "evidence": [],
        "scores": {"client": 0.0, "server": 0.0, "proxy": 0.0},
    }
    if not os.path.isdir(path):
        return info

    marker_path = os.path.join(path, INSTANCE_MARKER)
    explicit = None
    if os.path.isfile(marker_path):
        try:
            explicit = json.loads(open(marker_path, encoding="utf-8").read())
            info["evidence"].append(f"marker:{INSTANCE_MARKER}")
            info["placeholder"] = bool(explicit.get("placeholder"))
            info["loader"] = explicit.get("loader")
            info["name"] = explicit.get("name")
        except Exception:
            explicit = None

    for score_map, kind in ((CLIENT_MARKERS, "client"), (SERVER_MARKERS, "server"),
                            (PROXY_MARKERS, "proxy")):
        for name, weight in score_map.items():
            if _has(path, name):
                info["scores"][kind] += weight
                info["evidence"].append(name)

    for name in AMBIGUOUS_DIRS:
        if _has(path, name):
            info["scores"]["client"] += 0.5
            info["scores"]["server"] += 0.5
            info["evidence"].append(f"{name}/")

    if explicit and explicit.get("kind"):
        info["kind"] = explicit["kind"]
    else:
        best = max(info["scores"], key=info["scores"].get)
        info["kind"] = best if info["scores"][best] > 0 else "unknown"
    if info["kind"] == "proxy":
        info["server_like"] = True

    if not info["placeholder"]:
        kind = info["kind"]
        if kind in ("server", "proxy"):
            runtime = any(_has(path, n) for n in
                          ("world", "server.jar", "paper.jar", "purpur.jar",
                           "fabric-server-launch.jar"))
            plugin_jars = False
            plugins_dir = os.path.join(path, "plugins")
            if os.path.isdir(plugins_dir):
                plugin_jars = any(n.endswith(".jar") for n in os.listdir(plugins_dir))
            info["placeholder"] = not (runtime or plugin_jars) and (
                _has(path, "server.properties") or _has(path, "eula.txt")
                or _has(path, "velocity.toml") or bool(explicit)
            )
        elif kind == "client":
            runtime = any(_has(path, n) for n in ("versions", "libraries", "assets"))
            mod_jars = False
            mods_dir = os.path.join(path, "mods")
            if os.path.isdir(mods_dir):
                mod_jars = any(n.endswith(".jar") for n in os.listdir(mods_dir))
            info["placeholder"] = not (runtime or mod_jars) and (
                _has(path, "options.txt") or bool(explicit)
            )

    return info


def init_instance(directory: str, kind: str = "server", placeholder: bool = True,
                  loader: Optional[str] = None, name: Optional[str] = None,
                  force: bool = False) -> Dict[str, Any]:
    path = os.path.abspath(os.path.expanduser(directory or "."))
    marker_path = os.path.join(path, INSTANCE_MARKER)
    if os.path.exists(marker_path) and not force:
        if JSON_OUTPUT:
            emit_json({"ok": False, "error": "instance marker already exists", "path": marker_path})
        else:
            eprint(f"Instance already initialized at {path} (use --force to overwrite).")
        return {"ok": False}
    os.makedirs(path, exist_ok=True)

    if kind == "server":
        if not _has(path, "server.properties"):
            with open(os.path.join(path, "server.properties"), "w", encoding="utf-8") as fh:
                fh.write("motd=A Modrinth CLI server\nonline-mode=true\nserver-port=25565\n")
        if not _has(path, "eula.txt"):
            with open(os.path.join(path, "eula.txt"), "w", encoding="utf-8") as fh:
                fh.write("# https://aka.ms/MinecraftEULA\neula=false\n")
        for sub in ("plugins", "config", "logs"):
            os.makedirs(os.path.join(path, sub), exist_ok=True)
    elif kind == "proxy":
        for sub in ("plugins", "logs"):
            os.makedirs(os.path.join(path, sub), exist_ok=True)
        if loader == "velocity" and not _has(path, "velocity.toml"):
            with open(os.path.join(path, "velocity.toml"), "w", encoding="utf-8") as fh:
                fh.write("# Minimal Velocity placeholder\nbind = \"0.0.0.0:25565\"\n")
    elif kind == "client":
        for sub in ("mods", "config", "resourcepacks", "shaderpacks", "saves", "logs"):
            os.makedirs(os.path.join(path, sub), exist_ok=True)
        if not _has(path, "options.txt"):
            with open(os.path.join(path, "options.txt"), "w", encoding="utf-8") as fh:
                fh.write("lang:en_us\n")
    else:
        eprint(f"Unknown instance kind '{kind}' (use client, server, or proxy).")
        return {"ok": False}

    marker = {
        "format": 1,
        "kind": kind,
        "placeholder": bool(placeholder),
        "loader": loader,
        "name": name or os.path.basename(path) or kind,
        "created": utcnow(),
    }
    with open(marker_path, "w", encoding="utf-8") as fh:
        json.dump(marker, fh, indent=2)
    detected = detect_instance(path)
    if JSON_OUTPUT:
        emit_json(detected)
    else:
        print(f"Initialized {kind} instance at {path}"
              f"{' (placeholder)' if placeholder else ''}.")
    return detected


def print_instance(info: Dict[str, Any]) -> None:
    if JSON_OUTPUT:
        emit_json(info)
        return
    status = "placeholder" if info.get("placeholder") else "ready"
    print(f"Path:        {info['path']}")
    print(f"Kind:        {info.get('kind')}")
    print(f"State:       {status}")
    if info.get("loader"):
        print(f"Loader:      {info['loader']}")
    print(f"Scores:      client={info['scores']['client']} "
          f"server={info['scores']['server']} proxy={info['scores']['proxy']}")
    print(f"Evidence:    {', '.join(info.get('evidence', [])) or '(none)'}")


# === PART4 ===


# ---------------------------------------------------------------------------
# TOML and pack manifests
# ---------------------------------------------------------------------------

def _strip_toml_comment(line: str) -> str:
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote and (i == 0 or line[i - 1] != "\\"):
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#":
            return line[:i]
    return line


def parse_simple_toml(text: str) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    current: Dict[str, Any] = data
    for raw in text.splitlines():
        line = _strip_toml_comment(raw).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            node = data
            for part in section.split("."):
                node = node.setdefault(part.strip(), {})
            current = node
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().strip('"')
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            try:
                parsed: Any = json.loads(value)
            except Exception:
                parsed = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            parsed = value[1:-1]
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            parsed = []
            if inner:
                for item in inner.split(","):
                    item = item.strip()
                    if item.startswith('"') and item.endswith('"'):
                        try:
                            parsed.append(json.loads(item))
                        except Exception:
                            parsed.append(item[1:-1])
                    elif item.startswith("'") and item.endswith("'"):
                        parsed.append(item[1:-1])
                    else:
                        parsed.append(item)
        elif value.lower() in ("true", "false"):
            parsed = value.lower() == "true"
        else:
            try:
                parsed = int(value)
            except ValueError:
                try:
                    parsed = float(value)
                except ValueError:
                    parsed = value
        current[key] = parsed
    return data


def parse_toml(text: str) -> Dict[str, Any]:
    if tomllib is not None:
        return tomllib.loads(text)
    return parse_simple_toml(text)


def _toml_key(key: str) -> str:
    if re.match(r"^[A-Za-z0-9_-]+$", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise ValueError(f"Unsupported TOML value: {value!r}")


def dump_toml(data: Dict[str, Any]) -> str:
    lines: List[str] = []

    def write_table(table: Dict[str, Any], prefix: str = "") -> None:
        scalars = {k: v for k, v in table.items() if not isinstance(v, dict)}
        tables = {k: v for k, v in table.items() if isinstance(v, dict)}
        for key, value in scalars.items():
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
        for key, value in tables.items():
            name = f"{prefix}.{_toml_key(key)}" if prefix else _toml_key(key)
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"[{name}]")
            write_table(value, name)

    write_table(data)
    return "\n".join(lines) + "\n"


def load_config_safe() -> Dict[str, Any]:
    return load_config()


def _manifest_fingerprint(data: Dict[str, Any]) -> str:
    relevant = {
        "mods": data.get("mods", {}),
        "sources": data.get("sources", {}),
        "datapacks": data.get("datapacks", {}),
        "game_version": data.get("game_version"),
        "loader": data.get("loader"),
        "pack_type": data.get("pack_type"),
    }
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()


CF_LOADER_IDS = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}


def resolve_github_release_asset(owner: str, repo: str, tag: str = "latest") -> Optional[Dict[str, Any]]:
    release = "latest" if tag in ("", "latest") else f"tags/{tag}"
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/{release}"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    try:
        status, _, raw = _http(url, headers=headers)
    except ConnectionError:
        return None
    if status != 200:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    for asset in data.get("assets", []):
        if asset.get("name", "").endswith((".jar", ".zip")):
            return {
                "filename": asset["name"],
                "url": asset["browser_download_url"],
                "size": asset.get("size", 0),
                "version": data.get("tag_name", tag),
            }
    return None


def cf_request(endpoint: str, params: Optional[Dict[str, Any]] = None) -> Any:
    key = load_config().get("cf_api_key") or os.environ.get("CURSEFORGE_API_KEY")
    if not key:
        return None
    url = endpoint if endpoint.startswith("http") else f"{CF_API_BASE}{endpoint}"
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    headers = {"User-Agent": USER_AGENT, "x-api-key": key, "Accept": "application/json"}
    try:
        status, _, raw = _http(url, headers=headers)
    except ConnectionError:
        return None
    if status != 200:
        return None
    return json.loads(raw.decode("utf-8"))


def resolve_curseforge(identifier: str, game_version: Optional[str] = None,
                       loader: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if identifier.isdigit():
        mod_id = int(identifier)
        mod = None
    else:
        data = cf_request("/mods/search", {"gameId": 432, "slug": identifier,
                                           "classId": 6, "pageSize": 5})
        mods = (data or {}).get("data") or []
        mod = mods[0] if mods else None
        if not mod:
            data = cf_request("/mods/search", {"gameId": 432, "searchFilter": identifier,
                                               "classId": 6, "pageSize": 5})
            mods = (data or {}).get("data") or []
            mod = mods[0] if mods else None
        if not mod:
            return None
        mod_id = mod["id"]

    params: Dict[str, Any] = {"pageSize": 50}
    if game_version:
        params["gameVersion"] = game_version
    if loader and loader in CF_LOADER_IDS:
        params["modLoaderType"] = CF_LOADER_IDS[loader]
    files_data = cf_request(f"/mods/{mod_id}/files", params) or {}
    files = files_data.get("data") or []
    if not files:
        return None
    chosen = files[0]
    filename = chosen["fileName"]
    url = chosen.get("downloadUrl")
    if not url:
        fid = int(chosen["id"])
        url = f"https://edge.forgecdn.net/files/{fid // 1000}/{fid % 1000}/{urllib.parse.quote(filename)}"
    sha1 = None
    for digest in chosen.get("hashes", []):
        if digest.get("algo") == 1:
            sha1 = digest.get("value")
    return {
        "source": "curseforge",
        "project_id": str(mod_id),
        "slug": mod.get("slug") if mod else identifier,
        "title": (mod or {}).get("name", identifier),
        "version_id": str(chosen["id"]),
        "version_number": chosen.get("displayName") or filename,
        "filename": filename,
        "url": url,
        "file_size": chosen.get("fileLength", 0),
        "hashes": {"sha1": sha1, "sha512": None},
        "project_type": "mod",
        "kind": "plugin" if loader in PLUGIN_LOADERS else "mod",
        "loaders": [loader] if loader else [],
        "game_versions": chosen.get("gameVersions", []),
        "license": (mod or {}).get("license", {}),
        "dependencies": [],
        "spec": chosen.get("displayName"),
    }


class PackManager:
    """Declarative pack manifest (pack.toml) plus a reproducible lockfile."""

    def __init__(self, pack_file: str = "pack.toml"):
        self.pack_file = os.path.abspath(pack_file)
        self.dir = os.path.dirname(self.pack_file) or "."
        self.lock_file = os.path.join(self.dir, "pack.lock")

    def exists(self) -> bool:
        return os.path.exists(self.pack_file)

    def load(self) -> Dict[str, Any]:
        if not self.exists():
            return {}
        with open(self.pack_file, "r", encoding="utf-8") as fh:
            data = parse_toml(fh.read())
        data.setdefault("mods", {})
        data.setdefault("sources", {})
        data.setdefault("datapacks", {})
        data.setdefault("pack_type", "modpack")
        return data

    def save(self, data: Dict[str, Any]) -> None:
        with open(self.pack_file, "w", encoding="utf-8") as fh:
            fh.write(dump_toml(data))

    def _local_path(self, name: str, value: Any, kind: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"local {kind} '{name}' must be a file path")
        path = os.path.expanduser(value.strip())
        if not os.path.isabs(path):
            path = os.path.join(self.dir, path)
        path = os.path.normpath(path)
        if not os.path.isfile(path):
            raise ValueError(f"local {kind} '{name}' not found: {path}")
        return path

    def init(self, name: Optional[str] = None, author: Optional[str] = None,
             game_version: Optional[str] = None, loader: Optional[str] = None,
             pack_type: str = "modpack", summary: Optional[str] = None) -> Dict[str, Any]:
        cfg = load_config()
        interactive = sys.stdin.isatty()
        if name is None:
            name = (input("Pack Name [Default Pack]: ").strip() if interactive else "") or "Default Pack"
        if author is None:
            default_author = cfg.get("author", "Player")
            author = (input(f"Author [{default_author}]: ").strip() if interactive else "") or default_author
        if game_version is None:
            default_gv = cfg.get("version", "1.20.1")
            game_version = (input(f"Game Version [{default_gv}]: ").strip() if interactive else "") or default_gv
        if loader is None:
            default_ld = cfg.get("loader", "fabric")
            loader = (input(f"Loader [{default_ld}]: ").strip() if interactive else "") or default_ld
        data = {
            "name": name,
            "author": author,
            "version": "1.0.0",
            "summary": summary or f"{name} built with Modrinth CLI",
            "game_version": game_version,
            "loader": loader,
            "pack_type": pack_type,
            "mods": {},
            "sources": {},
            "datapacks": {},
            "datapacks_dir": "world/datapacks",
        }
        self.save(data)
        os.makedirs(os.path.join(self.dir, "overrides"), exist_ok=True)
        if pack_type == "pluginpack":
            os.makedirs(os.path.join(self.dir, "server-overrides"), exist_ok=True)
        print(f"Initialized '{self.pack_file}'.")
        return data

    def add(self, slug: str, source: str = "modrinth", version: Optional[str] = None,
            pin: bool = False, channel: Optional[str] = None,
            datapack: bool = False) -> Dict[str, Any]:
        data = self.load()
        if not data:
            raise ValueError("pack.toml not found; run 'pack init' first")
        mods = data.setdefault("mods", {})
        sources = data.setdefault("sources", {})

        if datapack or source == "local" and datapack:
            data.setdefault("datapacks", {})[slug] = version or ""
            sources[slug] = "local"
            self.save(data)
            print(f"Added local datapack '{slug}'.")
            return data

        if source == "modrinth":
            project = _request(f"/project/{slug}")
            if not project:
                raise ValueError(f"project '{slug}' not found on Modrinth")
            clean = project["slug"]
            if version is None:
                if pin:
                    entry = self._resolve_modrinth(clean, "latest", data, channel)
                    if not entry:
                        raise ValueError(f"could not resolve a version for '{clean}'")
                    version = f"id:{entry['version_id']}"
                else:
                    version = "latest"
            mods[clean] = version
            sources[clean] = "modrinth"
            print(f"Added {project['title']} ({clean}) @ {version}.")
        elif source == "github":
            repo = slug.split("#", 1)[0]
            tag = slug.split("#", 1)[1] if "#" in slug else (version or "latest")
            mods[repo] = tag
            sources[repo] = "github"
            print(f"Added GitHub mod '{repo}' @ {tag}.")
        elif source == "curseforge":
            mods[slug] = version or "latest"
            sources[slug] = "curseforge"
            print(f"Added CurseForge mod '{slug}'.")
        elif source == "local":
            path = self._local_path(slug, version or slug, "mod")
            key = slug
            mods[key] = os.path.relpath(path, self.dir)
            sources[key] = "local"
            print(f"Added local mod '{key}'.")
        else:
            raise ValueError(f"unknown source '{source}'")
        self.save(data)
        return data

    def remove(self, slug: str, delete_local: bool = True, yes: bool = False) -> Dict[str, Any]:
        data = self.load()
        if not data:
            return {"removed": False}
        mods = data.get("mods", {})
        datapacks = data.get("datapacks", {})
        sources = data.get("sources", {})
        in_mods = slug in mods
        in_datapacks = slug in datapacks
        if not in_mods and not in_datapacks:
            print(f"'{slug}' is not in {self.pack_file}.")
            return {"removed": False}
        if in_mods:
            del mods[slug]
        if in_datapacks:
            del datapacks[slug]
        sources.pop(slug, None)
        self.save(data)

        removed_files = []
        if delete_local:
            lock = self._load_lock()
            entry = (lock.get("mods") or {}).get(slug)
            candidates = []
            if entry:
                candidates.append(entry.get("filename"))
            for base in (os.path.join(self.dir, "mods"), os.path.join(self.dir, "plugins"),
                         os.path.join(self.dir, data.get("datapacks_dir", "world/datapacks"))):
                if not os.path.isdir(base):
                    continue
                for name in os.listdir(base):
                    if name in candidates or name == os.path.basename(slug):
                        candidates_path = os.path.join(base, name)
                        if not yes and sys.stdin.isatty():
                            if input(f"Delete {candidates_path}? [y/N]: ").strip().lower() != "y":
                                continue
                        try:
                            os.remove(candidates_path)
                            removed_files.append(candidates_path)
                        except OSError as exc:
                            eprint(f"Could not delete {candidates_path}: {exc}")
        if in_mods or in_datapacks:
            lock = self._load_lock()
            (lock.get("mods") or {}).pop(slug, None)
            (lock.get("datapacks") or {}).pop(slug, None)
            self._save_lock(lock)
        print(f"Removed '{slug}' from {self.pack_file}.")
        return {"removed": True, "files": removed_files}

    # -- resolution ---------------------------------------------------------

    def _manifest_versions(self, project_id: str, game_version: Optional[str],
                           loader: Optional[str]) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if loader:
            params["loaders"] = json.dumps([loader])
        if game_version:
            params["game_versions"] = json.dumps([game_version])
        return _request(f"/project/{project_id}/version", params) or []

    def _resolve_modrinth(self, slug: str, spec: str, data: Dict[str, Any],
                          channel: Optional[str] = None) -> Optional[Dict[str, Any]]:
        project = _request(f"/project/{slug}")
        if not project:
            return None
        gv = data.get("game_version")
        ld = data.get("loader")
        selected = None
        if spec.startswith("id:"):
            selected = _request(f"/version/{spec[3:]}")
        elif spec.startswith("version:"):
            versions = _request(f"/project/{project['id']}/version") or []
            selected = select_version(versions, version_number=spec[8:])
        elif spec in ("", "latest", "pinned"):
            selected = select_version(self._manifest_versions(project["id"], gv, ld), channel=channel)
        else:
            versions = _request(f"/project/{project['id']}/version") or []
            selected = select_version(versions, version_number=spec, version_id=spec)
            if not selected:
                selected = select_version(self._manifest_versions(project["id"], gv, ld), channel=channel)
        if not selected:
            return None
        primary = get_primary_file(selected.get("files", []))
        if not primary:
            return None
        loaders = selected.get("loaders", [])
        kind = detect_kind(project.get("project_type", "mod"), loaders)
        filename = primary["filename"]
        return {
            "source": "modrinth",
            "spec": spec,
            "project_id": project["id"],
            "slug": project.get("slug", slug),
            "title": project.get("title", slug),
            "version_id": selected.get("id"),
            "version_number": selected.get("version_number"),
            "filename": filename,
            "path": f"{LOADER_DIRS.get(kind, 'mods')}/{filename}",
            "url": primary["url"],
            "hashes": {
                "sha1": primary.get("hashes", {}).get("sha1"),
                "sha512": primary.get("hashes", {}).get("sha512"),
            },
            "file_size": primary.get("size", 0),
            "project_type": project.get("project_type", "mod"),
            "kind": kind,
            "loaders": loaders,
            "game_versions": selected.get("game_versions", []),
            "license": project.get("license", {}),
            "env": {
                "client": project.get("client_side", "required"),
                "server": project.get("server_side", "required"),
            },
            "dependencies": [d for d in selected.get("dependencies", []) if d.get("project_id")],
        }

    def _resolve_github(self, slug: str, spec: str) -> Optional[Dict[str, Any]]:
        owner, repo = slug.split("/", 1)
        asset = resolve_github_release_asset(owner, repo, spec or "latest")
        if not asset:
            return None
        return {
            "source": "github",
            "spec": spec,
            "project_id": f"github:{slug}",
            "slug": slug,
            "title": slug,
            "version_id": asset.get("version"),
            "version_number": asset.get("version"),
            "filename": asset["filename"],
            "path": f"mods/{asset['filename']}",
            "url": asset["url"],
            "hashes": {"sha1": None, "sha512": None},
            "file_size": asset.get("size", 0),
            "project_type": "mod",
            "kind": "mod",
            "loaders": [],
            "game_versions": [],
            "license": {},
            "env": {"client": "required", "server": "required"},
            "dependencies": [],
        }

    def resolve_entry(self, slug: str, spec: str, data: Dict[str, Any],
                      channel: Optional[str] = None) -> Optional[Dict[str, Any]]:
        source = data.get("sources", {}).get(slug, "modrinth")
        if source == "modrinth":
            return self._resolve_modrinth(slug, spec, data, channel)
        if source == "github":
            return self._resolve_github(slug, spec)
        if source == "curseforge":
            entry = resolve_curseforge(slug, data.get("game_version"), data.get("loader"))
            if entry:
                entry["spec"] = spec
                entry["path"] = f"{LOADER_DIRS.get(entry['kind'], 'mods')}/{entry['filename']}"
            return entry
        if source == "local":
            path = self._local_path(slug, spec, "mod")
            filename = os.path.basename(path)
            kind = "plugin" if (data.get("pack_type") == "pluginpack"
                                or data.get("loader") in PLUGIN_LOADERS) else "mod"
            return {
                "source": "local",
                "spec": spec,
                "project_id": f"local:{slug}",
                "slug": slug,
                "title": slug,
                "version_id": None,
                "version_number": None,
                "filename": filename,
                "path": f"{LOADER_DIRS[kind]}/{filename}",
                "url": None,
                "hashes": {"sha1": get_file_hash(path, "sha1"),
                           "sha512": get_file_hash(path, "sha512")},
                "file_size": os.path.getsize(path),
                "project_type": kind,
                "kind": kind,
                "loaders": [],
                "game_versions": [],
                "license": {},
                "env": {"client": "unsupported" if kind == "plugin" else "required",
                        "server": "required"},
                "dependencies": [],
                "local_path": path,
            }
        return None

    def resolve_all(self, channel: Optional[str] = None,
                    auto_resolve: bool = False) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
        data = self.load()
        entries: Dict[str, Dict[str, Any]] = {}
        errors: List[str] = []
        for slug, spec in data.get("mods", {}).items():
            entry = self.resolve_entry(slug, spec, data, channel)
            if not entry:
                errors.append(f"could not resolve {slug} ({data.get('sources', {}).get(slug, 'modrinth')})")
                continue
            if entry["source"] == "modrinth":
                pinned = spec.startswith("id:") or spec.startswith("version:")
                if pinned and data.get("game_version") and entry["game_versions"]:
                    if data["game_version"] not in entry["game_versions"]:
                        errors.append(f"{slug} {entry['version_number']} does not target MC "
                                      f"{data['game_version']}")
                        continue
            entries[slug] = entry

        if auto_resolve:
            changed = True
            while changed:
                changed = False
                known_ids = {e.get("project_id") for e in entries.values()}
                for entry in list(entries.values()):
                    for dep in entry.get("dependencies", []):
                        if dep.get("dependency_type") != "required":
                            continue
                        pid = dep.get("project_id")
                        if not pid or pid in known_ids:
                            continue
                        dep_entry = self._resolve_modrinth(pid, "latest", data, channel)
                        if dep_entry:
                            entries[dep_entry["slug"]] = dep_entry
                            known_ids.add(pid)
                            changed = True
                        else:
                            errors.append(f"could not resolve dependency {pid} of {entry['slug']}")
        return entries, errors

    # -- lockfile -----------------------------------------------------------

    def _load_lock(self) -> Dict[str, Any]:
        if not os.path.exists(self.lock_file):
            return {}
        try:
            return json.loads(open(self.lock_file, encoding="utf-8").read())
        except Exception:
            return {}

    def _save_lock(self, lock: Dict[str, Any]) -> None:
        with open(self.lock_file, "w", encoding="utf-8") as fh:
            json.dump(lock, fh, indent=2, sort_keys=True)

    def _make_lock(self, data: Dict[str, Any], entries: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "format": 1,
            "generated": utcnow(),
            "name": data.get("name"),
            "version": data.get("version"),
            "game_version": data.get("game_version"),
            "loader": data.get("loader"),
            "pack_type": data.get("pack_type", "modpack"),
            "manifest_hash": _manifest_fingerprint(data),
            "mods": entries,
            "datapacks": data.get("datapacks", {}),
        }

    def lock(self, channel: Optional[str] = None, auto_resolve: bool = False) -> Dict[str, Any]:
        data = self.load()
        if not data:
            raise ValueError("pack.toml not found")
        entries, errors = self.resolve_all(channel, auto_resolve)
        if errors:
            for error in errors:
                eprint(f"Error: {error}")
            return {"ok": False, "errors": errors}
        lock = self._make_lock(data, entries)
        self._save_lock(lock)
        if JSON_OUTPUT:
            emit_json(lock)
        else:
            print(f"Locked {len(entries)} entries -> {self.lock_file}")
        return lock

    # -- sync / outdated / update ------------------------------------------

    def _entry_dest(self, base: str, entry: Dict[str, Any]) -> str:
        basename = os.path.basename(os.path.normpath(base)).lower()
        if basename in KNOWN_DIRS:
            return os.path.join(base, entry["filename"])
        return os.path.join(base, entry.get("path") or f"mods/{entry['filename']}")

    def sync(self, target_dir: Optional[str] = None, auto_resolve: bool = False,
             jobs: int = 1, channel: Optional[str] = None, prune: bool = True) -> Dict[str, Any]:
        data = self.load()
        if not data:
            raise ValueError("pack.toml not found")
        entries, errors = self.resolve_all(channel, auto_resolve)
        if errors:
            for error in errors:
                eprint(f"Error: {error}")
            return {"ok": False, "errors": errors, "downloads": []}

        base = os.path.abspath(os.path.expanduser(target_dir or self.dir))
        os.makedirs(base, exist_ok=True)
        previous = self._load_lock().get("mods", {})

        downloads: List[Dict[str, Any]] = []
        copies: List[Tuple[str, str, Dict[str, Any]]] = []
        for slug, entry in entries.items():
            dest_dir = os.path.dirname(self._entry_dest(base, entry))
            if entry["source"] == "local":
                copies.append((entry["local_path"], dest_dir, entry))
            else:
                downloads.append({
                    "url": entry["url"],
                    "dest_dir": dest_dir,
                    "filename": entry["filename"],
                    "sha512": entry["hashes"].get("sha512"),
                    "sha1": entry["hashes"].get("sha1"),
                })

        results = download_items(downloads, jobs=jobs) if downloads else []
        copied = []
        for src, dest_dir, entry in copies:
            os.makedirs(dest_dir, exist_ok=True)
            path = os.path.join(dest_dir, entry["filename"])
            try:
                shutil.copy2(src, path)
                copied.append({"filename": entry["filename"], "path": path, "ok": True})
            except OSError as exc:
                copied.append({"filename": entry["filename"], "path": None,
                               "ok": False, "error": str(exc)})

        # Local datapacks
        dp_dir = os.path.join(base, data.get("datapacks_dir", "world/datapacks"))
        for name, spec in data.get("datapacks", {}).items():
            try:
                src = self._local_path(name, spec, "datapack")
                os.makedirs(dp_dir, exist_ok=True)
                shutil.copy2(src, os.path.join(dp_dir, os.path.basename(src)))
                copied.append({"filename": os.path.basename(src),
                               "path": os.path.join(dp_dir, os.path.basename(src)), "ok": True})
            except ValueError as exc:
                eprint(f"Error: {exc}")

        new_lock = self._make_lock(data, entries)
        new_files = {e["filename"] for e in entries.values() if e["source"] != "local"}
        pruned = []
        if prune:
            for slug, old in previous.items():
                if old.get("filename") in new_files:
                    continue
                old_path = old.get("path") or f"mods/{old.get('filename')}"
                candidate = os.path.join(base, old_path)
                if os.path.isfile(candidate):
                    try:
                        os.remove(candidate)
                        pruned.append(candidate)
                    except OSError:
                        pass
            for root, _, files in os.walk(base):
                for name in files:
                    if name.endswith(".part"):
                        try:
                            os.remove(os.path.join(root, name))
                        except OSError:
                            pass

        self._save_lock(new_lock)
        all_results = results + copied
        ok = bool(all_results) and all(r.get("ok") for r in all_results)
        summary = {
            "ok": ok,
            "pack": data.get("name"),
            "target": base,
            "installed": len(all_results),
            "pruned": pruned,
            "downloads": all_results,
        }
        if JSON_OUTPUT:
            emit_json(summary)
        else:
            print(f"\nSynced {sum(1 for r in all_results if r.get('ok'))}/{len(all_results)} "
                  f"entries -> {base}")
            if pruned:
                print(f"Pruned {len(pruned)} stale file(s).")
        return summary

    def outdated(self, channel: Optional[str] = None) -> List[Dict[str, Any]]:
        data = self.load()
        lock = self._load_lock()
        if not lock:
            eprint("No pack.lock found; run 'pack lock' or 'pack sync' first.")
            return []
        rows = []
        for slug, spec in data.get("mods", {}).items():
            entry = (lock.get("mods") or {}).get(slug)
            if not entry:
                rows.append({"slug": slug, "status": "missing-lock"})
                continue
            if entry.get("source") != "modrinth":
                rows.append({"slug": slug, "status": "unmanaged", "source": entry.get("source")})
                continue
            latest = self._resolve_modrinth(slug, "latest", data, channel)
            if not latest:
                rows.append({"slug": slug, "status": "unresolvable"})
                continue
            pinned = spec.startswith("id:") or spec.startswith("version:")
            rows.append({
                "slug": slug,
                "title": entry.get("title"),
                "current": entry.get("version_number"),
                "latest": latest.get("version_number"),
                "outdated": latest.get("version_id") != entry.get("version_id"),
                "pinned": pinned,
                "status": "ok",
            })
        if JSON_OUTPUT:
            emit_json(rows)
        else:
            for row in rows:
                if row.get("status") != "ok":
                    print(f"{row['slug']}: {row['status']}")
                elif row["outdated"]:
                    print(f"{row['slug']}: {row['current']} -> {row['latest']}"
                          f"{' (pinned)' if row['pinned'] else ''}")
                else:
                    print(f"{row['slug']}: up to date ({row['current']})")
        return rows

    def update(self, channel: Optional[str] = None, jobs: int = 1,
               unpin: bool = False) -> Dict[str, Any]:
        data = self.load()
        if unpin:
            for slug, spec in list(data.get("mods", {}).items()):
                if data.get("sources", {}).get(slug, "modrinth") == "modrinth":
                    data["mods"][slug] = "latest"
            self.save(data)
        return self.sync(self.dir, jobs=jobs, channel=channel, prune=True)

    # -- export -------------------------------------------------------------

    def _ensure_lock(self, channel: Optional[str] = None,
                     offline: bool = False) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
        data = self.load()
        lock = self._load_lock()
        fingerprint = _manifest_fingerprint(data)
        if lock.get("manifest_hash") == fingerprint and lock.get("mods"):
            return data, lock, []
        if offline:
            if lock.get("mods"):
                return data, lock, ["using stale lock (offline)"]
            return data, {}, ["no lock available offline"]
        entries, errors = self.resolve_all(channel, auto_resolve=False)
        if errors:
            return data, {}, errors
        lock = self._make_lock(data, entries)
        self._save_lock(lock)
        return data, lock, []

    def export(self, export_format: str = "mrpack", output_file: Optional[str] = None,
               strict: bool = True, allow_unhashed: bool = False,
               channel: Optional[str] = None, offline: bool = False) -> Dict[str, Any]:
        data = self.load()
        if not data:
            raise ValueError("pack.toml not found")
        if export_format not in ("mrpack", "pluginpack"):
            raise ValueError("export format must be mrpack or pluginpack")
        if export_format == "pluginpack":
            data["pack_type"] = "pluginpack"
        data, lock, warnings = self._ensure_lock(channel, offline)
        if not lock:
            for warning in warnings:
                eprint(f"Error: {warning}")
            return {"ok": False, "errors": warnings}
        for warning in warnings:
            eprint(f"Warning: {warning}")

        pname = data.get("name", "pack")
        clean_name = re.sub(r"[^\w\-]", "_", pname)
        out_name = output_file or f"{clean_name}.{export_format}"
        gv = data.get("game_version", "1.20.1")
        ld = data.get("loader", "fabric")
        pluginpack = export_format == "pluginpack"

        errors: List[str] = []
        index_files: List[Dict[str, Any]] = []
        local_entries: List[Tuple[str, str]] = []
        datapacks_dir = str(data.get("datapacks_dir", "world/datapacks")).strip("/")

        for name, spec in data.get("datapacks", {}).items():
            try:
                src = self._local_path(name, spec, "datapack")
                if not src.lower().endswith(".zip"):
                    errors.append(f"datapack '{name}' must be a .zip")
                    continue
                local_entries.append((src, f"overrides/{datapacks_dir}/{os.path.basename(src)}"))
            except ValueError as exc:
                errors.append(str(exc))

        for slug, entry in (lock.get("mods") or {}).items():
            if entry.get("source") == "local":
                local_path = entry.get("local_path")
                if not local_path or not os.path.isfile(local_path):
                    try:
                        local_path = self._local_path(slug, entry.get("spec"), "mod")
                    except ValueError as exc:
                        errors.append(str(exc))
                        continue
                local_entries.append((local_path, f"overrides/{entry['path']}"))
                continue

            hashes = entry.get("hashes") or {}
            if strict and not (hashes.get("sha1") and hashes.get("sha512")) and not allow_unhashed:
                errors.append(f"{slug}: missing SHA1/SHA512 (use --allow-unhashed to permit)")
                continue
            env = entry.get("env") or {"client": "required", "server": "required"}
            if pluginpack:
                env = {"client": "unsupported", "server": "required"}
            item: Dict[str, Any] = {
                "path": entry.get("path") or f"mods/{entry['filename']}",
                "env": env,
                "downloads": [entry["url"]],
                "fileSize": entry.get("file_size", 0),
            }
            if hashes.get("sha1") and hashes.get("sha512"):
                item["hashes"] = {"sha1": hashes["sha1"], "sha512": hashes["sha512"]}
            index_files.append(item)

        if errors and strict:
            for error in errors:
                eprint(f"Error: {error}")
            if JSON_OUTPUT:
                emit_json({"ok": False, "errors": errors})
            return {"ok": False, "errors": errors}

        loader_keys = {"fabric": "fabric-loader", "quilt": "quilt-loader", "forge": "forge",
                       "neoforge": "neoforge"}
        dependencies = {"minecraft": gv}
        dependencies[loader_keys.get(ld, ld)] = data.get("loader_version", "latest")
        index_name = "pluginpack.index.json" if pluginpack else "modrinth.index.json"
        index = {
            "formatVersion": 1,
            "game": "minecraft",
            "versionId": data.get("version", "1.0.0"),
            "name": pname,
            "summary": data.get("summary", ""),
            "files": index_files,
            "dependencies": dependencies,
        }
        if pluginpack:
            index["environment"] = "server"

        written: Set[str] = set()

        def add_file(zf: zipfile.ZipFile, full_path: str, arc: str) -> None:
            arc = arc.replace(os.sep, "/")
            if arc in written:
                return
            written.add(arc)
            zf.write(full_path, arc)

        with zipfile.ZipFile(out_name, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(index_name, json.dumps(index, indent=2))
            for local_path, arc in local_entries:
                add_file(zf, local_path, arc)
            override_dirs = ["overrides", "server-overrides"]
            if not pluginpack:
                override_dirs.append("client-overrides")
            for directory in override_dirs:
                root_dir = os.path.join(self.dir, directory)
                if not os.path.isdir(root_dir):
                    continue
                for root, _, files in os.walk(root_dir):
                    for name in files:
                        full_path = os.path.join(root, name)
                        rel = os.path.relpath(full_path, root_dir)
                        add_file(zf, full_path, f"{directory}/{rel}")

        result = {
            "ok": True,
            "format": export_format,
            "path": os.path.abspath(out_name),
            "indexed": len(index_files),
            "local": len(local_entries),
            "warnings": warnings,
        }
        if JSON_OUTPUT:
            emit_json(result)
        else:
            print(f"Exported {export_format} to {result['path']} "
                  f"({len(index_files)} indexed, {len(local_entries)} bundled).")
        return result

    # -- validate / list ----------------------------------------------------

    def validate(self, offline: bool = False) -> List[Dict[str, Any]]:
        issues: List[Dict[str, Any]] = []

        def add(level: str, code: str, message: str) -> None:
            issues.append({"level": level, "code": code, "message": message})

        if not self.exists():
            add("error", "manifest-missing", f"{self.pack_file} not found")
            return issues
        try:
            data = self.load()
        except Exception as exc:
            add("error", "manifest-invalid", str(exc))
            return issues

        for key in ("name", "version", "game_version", "loader"):
            if not data.get(key):
                add("error", "manifest-field", f"missing required field '{key}'")
        if data.get("pack_type") not in ("modpack", "pluginpack"):
            add("error", "pack-type", "pack_type must be modpack or pluginpack")
        if data.get("loader") in PLUGIN_LOADERS and data.get("pack_type") != "pluginpack":
            add("warn", "plugin-pack-type", "plugin loaders usually use pack_type = pluginpack")

        for slug, spec in data.get("mods", {}).items():
            source = data.get("sources", {}).get(slug, "modrinth")
            if source not in ("modrinth", "curseforge", "github", "local"):
                add("error", "source", f"{slug}: unknown source '{source}'")
                continue
            if source == "local":
                try:
                    self._local_path(slug, spec, "mod")
                except ValueError as exc:
                    add("error", "local-missing", str(exc))
            elif source == "github" and "/" not in slug:
                add("error", "github-slug", f"{slug}: expected owner/repo")
            elif source == "modrinth" and not offline:
                entry = self.resolve_entry(slug, spec, data)
                if not entry:
                    add("error", "resolve", f"{slug}: could not resolve {spec}")

        for name, spec in data.get("datapacks", {}).items():
            try:
                path = self._local_path(name, spec, "datapack")
                if not path.lower().endswith(".zip"):
                    add("error", "datapack-type", f"{name}: expected .zip")
            except ValueError as exc:
                add("error", "datapack-missing", str(exc))

        lock = self._load_lock()
        if lock:
            if lock.get("manifest_hash") != _manifest_fingerprint(data):
                add("warn", "lock-stale", "pack.lock is stale; run 'pack lock'")
            for slug in data.get("mods", {}):
                if slug not in (lock.get("mods") or {}):
                    add("warn", "lock-missing-entry", f"{slug} missing from pack.lock")
        else:
            add("warn", "lock-missing", "no pack.lock; run 'pack lock'")

        if JSON_OUTPUT:
            emit_json(issues)
        else:
            if not issues:
                print("Pack is valid.")
            for issue in issues:
                print(f"[{issue['level'].upper():5}] {issue['code']}: {issue['message']}")
        return issues

    def list(self) -> List[Dict[str, Any]]:
        data = self.load()
        lock = self._load_lock().get("mods", {})
        rows = []
        for slug, spec in data.get("mods", {}).items():
            entry = lock.get(slug, {})
            rows.append({
                "slug": slug,
                "source": data.get("sources", {}).get(slug, "modrinth"),
                "spec": spec,
                "locked_version": entry.get("version_number"),
                "filename": entry.get("filename"),
            })
        for name, spec in data.get("datapacks", {}).items():
            rows.append({"slug": name, "source": "local", "spec": spec,
                         "locked_version": None, "filename": os.path.basename(spec or "")})
        if JSON_OUTPUT:
            emit_json(rows)
        else:
            for row in rows:
                print(f"{row['slug']:30} {row['source']:11} {row['spec']:20} "
                      f"{row.get('locked_version') or '-'}")
        return rows


# === PART5 ===


# ---------------------------------------------------------------------------
# Pack import / generalized unpacking
# ---------------------------------------------------------------------------

def safe_archive_path(path: str) -> str:
    raw = str(path).replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"unsafe absolute archive path: {path}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"unsafe archive path traversal: {path}")
    return "/".join(parts)


def read_pack_archive(filepath: str) -> Tuple[str, Dict[str, Any]]:
    with zipfile.ZipFile(filepath) as zf:
        names = set(zf.namelist())
        if "pluginpack.index.json" in names:
            kind = "pluginpack"
            index_name = "pluginpack.index.json"
        elif "modrinth.index.json" in names:
            kind = "mrpack"
            index_name = "modrinth.index.json"
        else:
            raise ValueError("archive has no modrinth.index.json or pluginpack.index.json")
        return kind, json.loads(zf.read(index_name).decode("utf-8"))


def _loader_from_dependencies(deps: Dict[str, Any]) -> Optional[str]:
    reverse = {"fabric-loader": "fabric", "quilt-loader": "quilt", "forge": "forge",
               "neoforge": "neoforge"}
    for key in deps:
        if key == "minecraft":
            continue
        return reverse.get(key, key)
    return None


def _dependency_loader_key(loader: str) -> str:
    return {"fabric": "fabric-loader", "quilt": "quilt-loader"}.get(loader, loader)


class PackImporter:
    def __init__(self, pack_file: str = "pack.toml"):
        self.pm = PackManager(pack_file)

    def _entries_from_versions(self, versions_by_hash: Dict[str, Dict[str, Any]],
                               files: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]],
                                                                       List[Dict[str, Any]]]:
        project_ids = {v.get("project_id") for v in versions_by_hash.values() if v.get("project_id")}
        projects = bulk_projects(list(project_ids)) if project_ids else {}
        entries: Dict[str, Dict[str, Any]] = {}
        unresolved: List[Dict[str, Any]] = []
        for finfo in files:
            hashes = finfo.get("hashes") or {}
            version = versions_by_hash.get(hashes.get("sha512")) or versions_by_hash.get(hashes.get("sha1"))
            if not version:
                unresolved.append({"path": finfo.get("path"), "downloads": finfo.get("downloads", [])})
                continue
            project = projects.get(version.get("project_id"), {})
            slug = project.get("slug") or version.get("project_id")
            loaders = version.get("loaders", [])
            kind = detect_kind(project.get("project_type", "mod"), loaders)
            path = safe_archive_path(finfo.get("path") or f"{LOADER_DIRS.get(kind, 'mods')}/{finfo.get('filename', 'file.jar')}")
            entries[slug] = {
                "source": "modrinth",
                "spec": f"id:{version.get('id')}",
                "project_id": version.get("project_id"),
                "slug": slug,
                "title": project.get("title", slug),
                "version_id": version.get("id"),
                "version_number": version.get("version_number"),
                "filename": os.path.basename(path),
                "path": path,
                "url": (finfo.get("downloads") or [None])[0],
                "hashes": {"sha1": hashes.get("sha1"), "sha512": hashes.get("sha512")},
                "file_size": finfo.get("fileSize", 0),
                "project_type": project.get("project_type", "mod"),
                "kind": kind,
                "loaders": loaders,
                "game_versions": version.get("game_versions", []),
                "license": project.get("license", {}),
                "env": finfo.get("env") or {"client": "required", "server": "required"},
                "dependencies": version.get("dependencies", []),
            }
        return entries, unresolved

    def _extract_overrides(self, filepath: str, kind: str, force: bool) -> List[str]:
        extracted = []
        written: Set[str] = set()
        with zipfile.ZipFile(filepath) as zf:
            for name in zf.namelist():
                if name.endswith("/"):
                    continue
                if not name.startswith(("overrides/", "server-overrides/", "client-overrides/")):
                    continue
                if kind == "pluginpack" and name.startswith("client-overrides/"):
                    continue
                rel = safe_archive_path(name.split("/", 1)[1])
                target = os.path.join(self.pm.dir, rel)
                if os.path.exists(target) and not force and target not in written:
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as fh:
                    fh.write(zf.read(name))
                written.add(target)
                extracted.append(target)
        return extracted

    def import_pack(self, source: str, force: bool = False, name: Optional[str] = None,
                    pack_version: Optional[str] = None, game_version: Optional[str] = None,
                    loader: Optional[str] = None) -> Dict[str, Any]:
        if self.pm.exists() and not force:
            raise ValueError(f"{self.pm.pack_file} already exists (use --force to overwrite)")

        if source.startswith(("http://", "https://")):
            tempdir = tempfile.mkdtemp(prefix="modrinth-cli-import-")
            filename = os.path.basename(urllib.parse.urlparse(source).path) or "pack.mrpack"
            path = download_file(source, tempdir, filename, silent=True)
            if not path:
                raise ValueError(f"could not download '{source}'")
            return self._import_archive(path, force, name, pack_version, game_version, loader)

        if os.path.isdir(source):
            return self._import_directory(source, force, name, pack_version, game_version, loader)

        if not os.path.isfile(source):
            raise ValueError(f"import source not found: {source}")
        if source.endswith((".mrpack", ".pluginpack", ".zip")):
            return self._import_archive(source, force, name, pack_version, game_version, loader)
        raise ValueError("unsupported import source (use .mrpack, .pluginpack, a directory, or URL)")

    def _import_archive(self, filepath: str, force: bool, name: Optional[str],
                        pack_version: Optional[str], game_version: Optional[str],
                        loader: Optional[str]) -> Dict[str, Any]:
        kind, index = read_pack_archive(filepath)
        deps = index.get("dependencies") or {}
        gv = game_version or deps.get("minecraft")
        ld = loader or _loader_from_dependencies(deps)
        files = index.get("files", []) or []
        hashes = []
        for finfo in files:
            h = (finfo.get("hashes") or {}).get("sha512")
            if h:
                hashes.append(h)
        versions_by_hash = {}
        if hashes:
            versions_by_hash = _request("/version_files", method="POST",
                                        data={"hashes": hashes, "algorithm": "sha512"}) or {}
        entries, unresolved = self._entries_from_versions(versions_by_hash, files)

        plugin_paths = any((f.get("path") or "").startswith("plugins/") for f in files)
        pack_type = "pluginpack" if (kind == "pluginpack" or plugin_paths
                                     or (ld in PLUGIN_LOADERS)) else "modpack"
        data = {
            "name": name or index.get("name") or "Imported Pack",
            "author": index.get("author", "Imported"),
            "version": pack_version or index.get("versionId") or "1.0.0",
            "summary": index.get("summary") or "Imported with Modrinth CLI",
            "game_version": gv or "1.20.1",
            "loader": ld or "fabric",
            "pack_type": pack_type,
            "mods": {slug: entry["spec"] for slug, entry in entries.items()},
            "sources": {slug: "modrinth" for slug in entries},
            "datapacks": {},
            "datapacks_dir": "world/datapacks",
        }
        self.pm.save(data)
        extracted = self._extract_overrides(filepath, kind, force)
        lock = self.pm._make_lock(data, entries)
        self.pm._save_lock(lock)
        result = {
            "ok": True,
            "format": kind,
            "pack_type": pack_type,
            "imported": len(entries),
            "unresolved": unresolved,
            "extracted": extracted,
            "path": self.pm.pack_file,
        }
        if JSON_OUTPUT:
            emit_json(result)
        else:
            print(f"Imported {len(entries)} projects from {kind} -> {self.pm.pack_file}")
            if extracted:
                print(f"Extracted {len(extracted)} override file(s).")
            for item in unresolved:
                eprint(f"Warning: could not identify {item['path']}")
        return result

    def _import_directory(self, source: str, force: bool, name: Optional[str],
                          pack_version: Optional[str], game_version: Optional[str],
                          loader: Optional[str]) -> Dict[str, Any]:
        cfg = load_config()
        gv = game_version or cfg.get("version") or "1.20.1"
        ld = loader or cfg.get("loader") or "fabric"
        results = scan_directory(source)
        projects = bulk_projects([r["project_id"] for r in results if r.get("project_id")]) if results else {}
        entries = {}
        for result in results:
            project = projects.get(result.get("project_id"), {})
            slug = project.get("slug") or result.get("project_id")
            kind = detect_kind(project.get("project_type", "mod"), result.get("loaders", []))
            entries[slug] = {
                "source": "modrinth", "spec": f"id:{result['version_id']}",
                "project_id": result.get("project_id"), "slug": slug,
                "title": project.get("title", slug),
                "version_id": result.get("version_id"),
                "version_number": result.get("version_number"),
                "filename": result["filename"],
                "path": f"{LOADER_DIRS.get(kind, 'mods')}/{result['filename']}",
                "url": None,
                "hashes": {"sha1": None, "sha512": result.get("sha512")},
                "file_size": os.path.getsize(result["filepath"]),
                "project_type": project.get("project_type", "mod"),
                "kind": kind, "loaders": result.get("loaders", []),
                "game_versions": result.get("game_versions", []),
                "license": project.get("license", {}),
                "env": {"client": project.get("client_side", "required"),
                        "server": project.get("server_side", "required")},
                "dependencies": result.get("dependencies", []),
            }
        pack_type = "pluginpack" if ld in PLUGIN_LOADERS else "modpack"
        data = {
            "name": name or os.path.basename(os.path.abspath(source)) or "Imported Pack",
            "author": cfg.get("author", "Player"),
            "version": pack_version or "1.0.0",
            "summary": "Imported from a local instance",
            "game_version": gv, "loader": ld, "pack_type": pack_type,
            "mods": {slug: entry["spec"] for slug, entry in entries.items()},
            "sources": {slug: "modrinth" for slug in entries},
            "datapacks": {}, "datapacks_dir": "world/datapacks",
        }
        self.pm.save(data)
        lock = self.pm._make_lock(data, entries)
        self.pm._save_lock(lock)
        result = {"ok": True, "format": "directory", "pack_type": pack_type,
                  "imported": len(entries), "unresolved": [], "extracted": [],
                  "path": self.pm.pack_file}
        if JSON_OUTPUT:
            emit_json(result)
        else:
            print(f"Imported {len(entries)} projects from {source} -> {self.pm.pack_file}")
        return result


def unpack_pack(filepath: str, dest_dir: Optional[str] = None,
                side: Optional[str] = None) -> bool:
    if not os.path.exists(filepath):
        eprint(f"Error: File '{filepath}' not found.")
        return False
    try:
        kind, index = read_pack_archive(filepath)
    except Exception as exc:
        eprint(f"Error: {exc}")
        return False

    dest = os.path.abspath(dest_dir or ".")
    os.makedirs(dest, exist_ok=True)
    if side is None:
        info = detect_instance(dest)
        side = "server" if info.get("kind") in ("server", "proxy") else (
            "client" if info.get("kind") == "client" else "both")
    if kind == "pluginpack":
        side = "server"

    if not JSON_OUTPUT:
        print(f"Unpacking {kind}: {index.get('name')} (v{index.get('versionId')}) -> {dest} "
              f"[{side}]")

    items = []
    for finfo in index.get("files", []):
        path = safe_archive_path(finfo.get("path", ""))
        env = finfo.get("env") or {}
        if side in ("client", "server") and env.get(side) == "unsupported":
            continue
        downloads = finfo.get("downloads") or []
        if not downloads:
            continue
        target = os.path.join(dest, os.path.dirname(path))
        items.append({
            "url": downloads[0],
            "dest_dir": target,
            "filename": os.path.basename(path),
            "sha512": (finfo.get("hashes") or {}).get("sha512"),
            "sha1": (finfo.get("hashes") or {}).get("sha1"),
            "silent": True,
        })
    results = download_items(items, jobs=JOBS)

    override_dirs = ["overrides"]
    if side in ("server", "both"):
        override_dirs.append("server-overrides")
    if side in ("client", "both"):
        override_dirs.append("client-overrides")
    extracted = 0
    with zipfile.ZipFile(filepath) as zf:
        for name in zf.namelist():
            if name.endswith("/") or not any(name.startswith(d + "/") for d in override_dirs):
                continue
            directory = next(d for d in override_dirs if name.startswith(d + "/"))
            rel = safe_archive_path(name.split("/", 1)[1])
            target = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(zf.read(name))
            extracted += 1

    ok = all(r.get("ok") for r in results) if results else True
    if JSON_OUTPUT:
        emit_json({"ok": ok, "format": kind, "side": side, "files": results,
                   "overrides_extracted": extracted})
    elif ok:
        print(f"Unpacked {len(results)} file(s) and {extracted} override(s).")
    return ok


# === PART6 ===


# ---------------------------------------------------------------------------
# Credits, licenses, audit
# ---------------------------------------------------------------------------

def _credit_rows(pm: PackManager, offline: bool = False) -> List[Dict[str, Any]]:
    data = pm.load()
    lock = pm._load_lock()
    entries = lock.get("mods") or {}
    if not entries:
        entries, _ = pm.resolve_all()
    rows = []
    for slug, entry in entries.items():
        project: Dict[str, Any] = {}
        members: List[Dict[str, Any]] = []
        if entry.get("source") == "modrinth" and not offline:
            pid = entry.get("project_id")
            if pid:
                project = _request(f"/project/{pid}") or {}
                members = _request(f"/project/{pid}/members") or []
        authors = []
        for member in members:
            user = member.get("user") if isinstance(member, dict) else None
            if isinstance(user, dict) and user.get("username"):
                authors.append(user["username"])
            elif isinstance(member, dict) and member.get("username"):
                authors.append(member["username"])
        license_info = project.get("license") or entry.get("license") or {}
        if isinstance(license_info, str):
            license_info = {"name": license_info}
        rows.append({
            "slug": slug,
            "title": project.get("title") or entry.get("title") or slug,
            "version": entry.get("version_number"),
            "source": entry.get("source", "modrinth"),
            "license": license_info.get("name") or license_info.get("id") or "Unknown",
            "license_id": license_info.get("id"),
            "license_url": license_info.get("url"),
            "authors": authors,
            "url": (project.get("source_url") or project.get("issues_url")
                    or (f"https://modrinth.com/project/{slug}"
                        if entry.get("source") == "modrinth" else "")),
        })
    rows.sort(key=lambda r: r["slug"].lower())
    return rows


def pack_credits(pm: PackManager, fmt: str = "md", offline: bool = False) -> List[Dict[str, Any]]:
    rows = _credit_rows(pm, offline)
    if fmt == "json":
        emit_json(rows)
        return rows
    if fmt == "md":
        print("| Project | Version | License | Authors | Source |")
        print("|---|---|---|---|---|")
        for row in rows:
            authors = ", ".join(row["authors"]) or "—"
            source = f"[{row['slug']}]({row['url']})" if row["url"] else row["slug"]
            print(f"| {source} | {row['version'] or '—'} | {row['license']} | {authors} | "
                  f"{row['source']} |")
        return rows
    for row in rows:
        print(f"{row['title']} ({row['slug']}) {row['version'] or ''} | "
              f"license: {row['license']} | authors: {', '.join(row['authors']) or '—'}")
    return rows


def pack_licenses(pm: PackManager, offline: bool = False) -> Dict[str, List[str]]:
    grouped: Dict[str, List[str]] = {}
    for row in _credit_rows(pm, offline):
        grouped.setdefault(row["license"], []).append(row["slug"])
    if JSON_OUTPUT:
        emit_json(grouped)
    else:
        for license_name, projects in sorted(grouped.items()):
            print(f"{license_name}: {', '.join(projects)}")
    return grouped


def pack_audit(pm: PackManager, offline: bool = False, strict: bool = False) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []

    def add(level: str, code: str, message: str) -> None:
        issues.append({"level": level, "code": code, "message": message})

    data = pm.load()
    if not data:
        add("error", "manifest-missing", "pack.toml not found")
        return issues
    lock = pm._load_lock()
    if not lock:
        add("error", "lock-missing", "pack.lock missing; run 'pack lock'")
        return issues
    if lock.get("manifest_hash") != _manifest_fingerprint(data):
        add("warn", "lock-stale", "pack.lock is stale; run 'pack lock'")

    entries = lock.get("mods") or {}
    seen_projects: Dict[str, str] = {}
    declared_ids = {e.get("project_id") for e in entries.values() if e.get("project_id")}

    for slug, spec in data.get("mods", {}).items():
        entry = entries.get(slug)
        if not entry:
            add("warn", "lock-missing-entry", f"{slug} missing from pack.lock")
            continue
        if spec == "latest" and data.get("sources", {}).get(slug, "modrinth") == "modrinth":
            add("warn", "unpinned", f"{slug} is not pinned (use 'pack add {slug} --pin')")
        pid = entry.get("project_id")
        if pid:
            if pid in seen_projects:
                add("warn", "duplicate-project", f"{slug} duplicates {seen_projects[pid]}")
            seen_projects[pid] = slug
        license_info = entry.get("license") or {}
        if isinstance(license_info, dict):
            license_name = license_info.get("name") or license_info.get("id")
        else:
            license_name = str(license_info) or None
        if license_name in (None, "", "Unknown"):
            add("warn", "license-unknown", f"{slug} has no license metadata")
        elif license_name.lower() in ("all rights reserved", "arr"):
            add("warn", "license-arr", f"{slug} is All Rights Reserved; redistribution may be limited")
        env = entry.get("env") or {}
        if data.get("pack_type") == "pluginpack" and env.get("server") == "unsupported":
            add("error", "wrong-side", f"{slug} does not support servers")
        if data.get("pack_type") == "modpack":
            if env.get("client") == "unsupported" and env.get("server") == "unsupported":
                add("error", "wrong-side", f"{slug} supports neither side")
        for dep in entry.get("dependencies", []):
            if dep.get("dependency_type") == "required" and dep.get("project_id"):
                if dep["project_id"] not in declared_ids:
                    add("warn", "dependency-missing",
                        f"{slug} requires {dep['project_id']} which is not in the pack")
        if entry.get("source") == "local":
            try:
                pm._local_path(slug, entry.get("spec"), "mod")
            except ValueError as exc:
                add("error", "local-missing", str(exc))

    if not any(i["level"] == "error" for i in issues):
        add("ok", "audit", "no blocking issues")
    if JSON_OUTPUT:
        emit_json(issues)
    else:
        for issue in issues:
            print(f"[{issue['level'].upper():5}] {issue['code']}: {issue['message']}")
    return issues


# === PART7 ===


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def auth_login(token: Optional[str] = None) -> Optional[Dict[str, Any]]:
    token = token or os.environ.get("MODRINTH_TOKEN")
    if not token:
        token = getpass.getpass("Modrinth token (input hidden): ").strip()
    if not token:
        eprint("No token provided.")
        return None
    cfg = load_config()
    previous = cfg.get("token")
    cfg["token"] = token
    save_config(cfg)
    user = _request("/user", auth=True)
    if not user:
        if previous:
            cfg["token"] = previous
        else:
            cfg.pop("token", None)
        save_config(cfg)
        eprint("Token rejected by Modrinth; nothing was saved.")
        return None
    result = {"ok": True, "username": user.get("username"), "id": user.get("id"),
              "token": redact_token(token)}
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print(f"Logged in as {user.get('username')} (id {user.get('id')}).")
    return result


def auth_status(emit: bool = True) -> Dict[str, Any]:
    env_token = os.environ.get("MODRINTH_TOKEN")
    cfg = load_config()
    token = env_token or cfg.get("token")
    source = "env" if env_token else ("config" if cfg.get("token") else "none")
    result: Dict[str, Any] = {"authenticated": False, "source": source,
                              "token": redact_token(token), "user": None}
    if token:
        user = _request("/user", auth=True)
        if user:
            result.update({"authenticated": True, "user": {
                "username": user.get("username"), "id": user.get("id")}})
    if emit and JSON_OUTPUT:
        emit_json(result)
    elif emit:
        if result["authenticated"]:
            print(f"Authenticated as {result['user']['username']} "
                  f"(token from {source}: {result['token']})")
        else:
            print("Not authenticated." + (" Token was rejected." if token else ""))
    return result


def auth_whoami() -> Optional[Dict[str, Any]]:
    status = auth_status(emit=False)
    return status.get("user") if status.get("authenticated") else None


def auth_logout() -> Dict[str, Any]:
    cfg = load_config()
    removed = cfg.pop("token", None) is not None
    save_config(cfg)
    result = {"ok": True, "removed": removed,
              "env_token_still_set": bool(os.environ.get("MODRINTH_TOKEN"))}
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print("Removed saved token." if removed else "No saved token.")
        if result["env_token_still_set"]:
            print("Note: MODRINTH_TOKEN is still set in the environment.")
    return result


# ---------------------------------------------------------------------------
# Write API helpers
# ---------------------------------------------------------------------------

def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _content_type(path: str) -> Optional[str]:
    return mimetypes.guess_type(path)[0]


def sync_description(project: str, filepath: str, dry_run: bool = False) -> Dict[str, Any]:
    if not os.path.isfile(filepath):
        eprint(f"Error: file '{filepath}' not found.")
        return {"ok": False, "error": "file not found"}
    body = open(filepath, encoding="utf-8").read()
    if not body.strip():
        eprint("Error: refusing to sync an empty description.")
        return {"ok": False, "error": "empty body"}
    result: Dict[str, Any] = {"ok": False, "project": project, "file": filepath,
                              "bytes": len(body.encode("utf-8")), "dry_run": dry_run}
    if dry_run:
        result["ok"] = True
        if JSON_OUTPUT:
            emit_json(result)
        else:
            print(f"Would PATCH {project} with {result['bytes']} bytes from {filepath}.")
        return result
    response = _request(f"/project/{project}", method="PATCH", data={"body": body})
    if response is None:
        result["error"] = "PATCH failed"
        if JSON_OUTPUT:
            emit_json(result)
        return result
    result["ok"] = True
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print(f"Synced {filepath} -> project {project} ({result['bytes']} bytes).")
    return result


def project_update(project: str, fields: Dict[str, Any], body_file: Optional[str] = None,
                   icon: Optional[str] = None) -> Dict[str, Any]:
    payload = {k: v for k, v in fields.items() if v is not None}
    if body_file:
        if not os.path.isfile(body_file):
            eprint(f"Error: body file '{body_file}' not found.")
            return {"ok": False, "error": "body file not found"}
        payload["body"] = open(body_file, encoding="utf-8").read()
    if not payload and not icon:
        eprint("Nothing to update.")
        return {"ok": False, "error": "no fields"}
    result: Dict[str, Any] = {"ok": False, "project": project, "updated": sorted(payload)}
    if payload:
        response = _request(f"/project/{project}", method="PATCH", data=payload)
        if response is None:
            result["error"] = "PATCH failed"
            if JSON_OUTPUT:
                emit_json(result)
            return result
    if icon:
        if not os.path.isfile(icon):
            eprint(f"Error: icon '{icon}' not found.")
            result["error"] = "icon not found"
            return result
        uploaded = _upload(f"/project/{project}/icon", {},
                           [("icon", os.path.basename(icon), _read_bytes(icon), _content_type(icon))],
                           method="PATCH")
        if uploaded is None:
            result["error"] = "icon upload failed"
            if JSON_OUTPUT:
                emit_json(result)
            return result
        result["icon"] = os.path.basename(icon)
    result["ok"] = True
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print(f"Updated project {project} ({', '.join(result['updated']) or 'icon'}).")
    return result


def project_create(fields: Dict[str, Any], body_file: Optional[str] = None,
                   icon: Optional[str] = None) -> Dict[str, Any]:
    payload = {k: v for k, v in fields.items() if v is not None}
    if body_file:
        payload["body"] = open(body_file, encoding="utf-8").read()
    if not payload.get("name") or not payload.get("slug"):
        eprint("Error: --name and --slug are required.")
        return {"ok": False, "error": "missing name/slug"}
    created = _request("/project", method="POST", data=payload)
    if not created:
        return {"ok": False, "error": "create failed"}
    project_id = created.get("id") if isinstance(created, dict) else None
    result = {"ok": True, "project": created}
    if icon and project_id:
        if not os.path.isfile(icon):
            result["icon_error"] = "icon not found"
        else:
            uploaded = _upload(f"/project/{project_id}/icon", {},
                               [("icon", os.path.basename(icon), _read_bytes(icon),
                                 _content_type(icon))], method="PATCH")
            result["icon_uploaded"] = uploaded is not None
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print(f"Created project {payload.get('title') or payload['name']} "
              f"({project_id or 'unknown id'}).")
    return result


def upload_version(project: str, files: Sequence[str], name: str, version_number: str,
                   changelog: str = "", game_versions: Optional[Sequence[str]] = None,
                   loaders: Optional[Sequence[str]] = None, version_type: str = "release",
                   featured: bool = False, status: str = "listed",
                   dependencies: Optional[Sequence[Dict[str, Any]]] = None,
                   dry_run: bool = False) -> Dict[str, Any]:
    project_info_data = _request(f"/project/{project}")
    if not project_info_data:
        eprint(f"Error: project '{project}' not found.")
        return {"ok": False, "error": "project not found"}
    missing = [f for f in files if not os.path.isfile(f)]
    if missing:
        eprint(f"Error: files not found: {', '.join(missing)}")
        return {"ok": False, "error": "files not found"}
    file_parts = [os.path.basename(f) for f in files]
    payload = {
        "name": name,
        "version_number": version_number,
        "changelog": changelog,
        "game_versions": list(game_versions or []),
        "loaders": list(loaders or []),
        "version_type": version_type,
        "featured": bool(featured),
        "status": status,
        "project_id": project_info_data.get("id"),
        "file_parts": file_parts,
        "dependencies": list(dependencies or []),
    }
    if not payload["game_versions"] or not payload["loaders"]:
        eprint("Error: at least one --game-version and one --loader are required.")
        return {"ok": False, "error": "missing game version/loader"}
    if dry_run:
        result = {"ok": True, "dry_run": True, "payload": payload, "files": file_parts}
        if JSON_OUTPUT:
            emit_json(result)
        else:
            print(json.dumps(payload, indent=2))
        return result
    created = _request("/version", method="POST", data=payload)
    if not created or not created.get("id"):
        return {"ok": False, "error": "version create failed"}
    version_id = created["id"]
    uploads = []
    for filepath in files:
        uploaded = _upload(f"/version/{version_id}/file", {},
                           [("file", os.path.basename(filepath), _read_bytes(filepath),
                             _content_type(filepath))])
        uploads.append({"file": os.path.basename(filepath), "ok": uploaded is not None})
    result = {"ok": all(u["ok"] for u in uploads), "version_id": version_id,
              "version_number": version_number, "uploads": uploads}
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print(f"Created version {version_number} ({version_id}) "
              f"with {sum(1 for u in uploads if u['ok'])}/{len(uploads)} file(s).")
    return result


def gallery_list(project: str) -> List[Dict[str, Any]]:
    images = _request(f"/project/{project}/gallery") or []
    if JSON_OUTPUT:
        emit_json(images)
    else:
        for image in images:
            print(f"{image.get('id')}  {image.get('title') or '(untitled)'}  "
                  f"{image.get('url')}")
    return images


def gallery_add(project: str, image: str, title: Optional[str] = None,
                description: Optional[str] = None, featured: bool = False) -> Dict[str, Any]:
    if not os.path.isfile(image):
        eprint(f"Error: image '{image}' not found.")
        return {"ok": False, "error": "image not found"}
    fields = {"featured": "true" if featured else "false"}
    if title:
        fields["title"] = title
    if description:
        fields["description"] = description
    result = _upload(f"/project/{project}/gallery", fields,
                     [("image", os.path.basename(image), _read_bytes(image),
                       _content_type(image))])
    if result is None:
        return {"ok": False, "error": "gallery upload failed"}
    if JSON_OUTPUT:
        emit_json(result)
    else:
        print(f"Added gallery image to {project}.")
    return {"ok": True, "image": result}


def gallery_remove(project: str, image_id: str) -> Dict[str, Any]:
    result = _request(f"/project/{project}/gallery/{image_id}", method="DELETE")
    if result is None:
        return {"ok": False, "error": "delete failed"}
    if JSON_OUTPUT:
        emit_json({"ok": True, "removed": image_id})
    else:
        print(f"Removed gallery image {image_id} from {project}.")
    return {"ok": True}


def list_notifications(mark_read: bool = False, ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    notifications = _request("/notifications") or []
    if mark_read:
        target_ids = list(ids or [])
        if not target_ids:
            target_ids = [n.get("id") for n in notifications if n.get("id")]
        if target_ids:
            _request("/notifications", method="PATCH", data={"ids": target_ids})
    if JSON_OUTPUT:
        emit_json(notifications)
    else:
        for note in notifications:
            print(f"{note.get('id')} [{note.get('type')}] {note.get('title') or ''}")
            if note.get("text"):
                print(f"  {note['text']}")
    return notifications


def follow_target(target_type: str, identifier: str, undo: bool = False) -> Dict[str, Any]:
    if target_type not in ("project", "user"):
        raise ValueError("target type must be project or user")
    method = "DELETE" if undo else "POST"
    data = None if undo else {}
    result = _request(f"/{target_type}/{identifier}/follow", method=method, data=data)
    if result is None:
        return {"ok": False, "error": "request failed"}
    action = "Unfollowed" if undo else "Followed"
    if JSON_OUTPUT:
        emit_json({"ok": True, "action": action.lower(), "target": identifier,
                   "type": target_type})
    else:
        print(f"{action} {target_type} {identifier}.")
    return {"ok": True}


# === PART8 ===


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modrinth",
        description="Modrinth CLI - search, download, manage mods and modpacks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  modrinth search "sodium" -v 1.20.1 -l fabric
  modrinth info sodium
  modrinth versions sodium -l fabric -n 5
  modrinth tags loader
  modrinth random -t mod -l fabric
  modrinth inspect user Dxrmy --json
""",
    )
    parser.add_argument("--version", action="version", version=f"modrinth-cli {__version__}")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument("--no-cache", action="store_true", help="Bypass the local download cache")
    parser.add_argument("--cache-dir", help="Override the download cache directory")

    sub = parser.add_subparsers(dest="command", help="Available commands")

    sub.add_parser("init", help="Interactively configure defaults")

    p_search = sub.add_parser("search", help="Search Modrinth for projects")
    p_search.add_argument("query", nargs="?", default="", help="Search query")
    p_search.add_argument("-t", "--type", choices=["mod", "modpack", "resourcepack", "shader"],
                          help="Filter by project type")
    p_search.add_argument("-v", "--version", action="append", help="Filter by Minecraft version")
    p_search.add_argument("-l", "--loader", action="append", help="Filter by loader")
    p_search.add_argument("-c", "--category", action="append", help="Filter by category")
    p_search.add_argument("-n", "--limit", type=int, default=10, help="Results limit (default: 10)")
    p_search.add_argument("-o", "--offset", type=int, default=0, help="Pagination offset")
    p_search.add_argument("-s", "--sort", default="relevance",
                          choices=["relevance", "downloads", "follows", "newest", "updated"])
    p_search.add_argument("-a", "--author", help="Filter by author username")
    p_search.add_argument("--license", dest="license_id", help="Filter by license id")
    p_search.add_argument("--client-side", choices=["required", "optional", "unsupported"])
    p_search.add_argument("--server-side", choices=["required", "optional", "unsupported"])
    p_search.add_argument("--open-source", action="store_true", default=None)
    p_search.add_argument("--open", dest="open_browser", action="store_true", help="Open results in a browser")

    p_tags = sub.add_parser("tags", help="List available tags")
    p_tags.add_argument("kind", nargs="?", default="category",
                        choices=["category", "loader", "game_version", "project_type", "license"])

    p_random = sub.add_parser("random", help="Pick a random project")
    p_random.add_argument("-t", "--type", choices=["mod", "modpack", "resourcepack", "shader"])
    p_random.add_argument("-v", "--version", action="append")
    p_random.add_argument("-l", "--loader", action="append")
    p_random.add_argument("-c", "--category", action="append")
    p_random.add_argument("-a", "--author")

    p_info = sub.add_parser("info", help="Get project metadata")
    p_info.add_argument("slug", help="Project slug or ID")
    p_info.add_argument("-p", "--get-property", help="Print only this property")

    p_versions = sub.add_parser("versions", help="List project versions")
    p_versions.add_argument("slug")
    p_versions.add_argument("-v", "--game-version", action="append", help="Filter by Minecraft version")
    p_versions.add_argument("-l", "--loader", action="append", help="Filter by loader")
    p_versions.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_versions.add_argument("-n", "--limit", type=int, default=20)

    p_cl = sub.add_parser("changelog", help="View release notes")
    p_cl.add_argument("slug")
    p_cl.add_argument("-c", "--count", type=int, default=1)
    p_cl.add_argument("-v", "--version", help="Exact version number or version ID")
    p_cl.add_argument("--mc", dest="game_version", help="Filter by Minecraft version")

    p_inspect = sub.add_parser("inspect", help="Deep technical JSON inspection")
    p_inspect.add_argument("target_type", choices=["project", "version", "user"])
    p_inspect.add_argument("identifier")

    p_cache = sub.add_parser("cache", help="Manage the download cache")
    p_cache.add_argument("action", choices=["status", "clear"])

    p_dl = sub.add_parser("download", help="Download projects")
    p_dl.add_argument("slugs", nargs="+")
    p_dl.add_argument("-v", "--version", help="Minecraft version")
    p_dl.add_argument("-l", "--loader", help="Mod loader")
    p_dl.add_argument("-d", "--dest", help="Destination directory")
    p_dl.add_argument("-R", "--auto-resolve", action="store_true", help="Download required dependencies")
    p_dl.add_argument("--version-id", help="Exact Modrinth version ID")
    p_dl.add_argument("--version-number", help="Exact version number")
    p_dl.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_dl.add_argument("--file", dest="file_name", help="Pick a specific filename")
    p_dl.add_argument("--side", choices=["client", "server"], help="Reject projects unsupported on this side")
    p_dl.add_argument("-j", "--jobs", type=int, help="Parallel downloads")

    p_inst = sub.add_parser("install", help="Bulk install from a slug list file")
    p_inst.add_argument("filepath")
    p_inst.add_argument("-v", "--version")
    p_inst.add_argument("-l", "--loader")
    p_inst.add_argument("-d", "--dest")
    p_inst.add_argument("-R", "--auto-resolve", action="store_true")
    p_inst.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_inst.add_argument("-j", "--jobs", type=int)

    p_upg = sub.add_parser("upgrade", help="Upgrade one .jar in place")
    p_upg.add_argument("file")
    p_upg.add_argument("-v", "--version")
    p_upg.add_argument("-l", "--loader")
    p_upg.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_upg.add_argument("-y", "--yes", action="store_true")

    p_upg_all = sub.add_parser("upgrade-all", help="Upgrade every .jar in a directory")
    p_upg_all.add_argument("-d", "--dir", default=".")
    p_upg_all.add_argument("-v", "--version")
    p_upg_all.add_argument("-l", "--loader")
    p_upg_all.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_upg_all.add_argument("-y", "--yes", action="store_true")

    p_scan = sub.add_parser("scan", help="Identify installed mods by hash")
    p_scan.add_argument("-d", "--dir", default=".")

    p_list = sub.add_parser("list", help="List installed mods with project names")
    p_list.add_argument("-d", "--dir", default=".")

    p_remove = sub.add_parser("remove", help="Remove an installed mod safely")
    p_remove.add_argument("target", help="Filename, slug, title, or version")
    p_remove.add_argument("-d", "--dir", default=".")
    p_remove.add_argument("-y", "--yes", action="store_true")
    p_remove.add_argument("--all", dest="all_matches", action="store_true")

    p_deps = sub.add_parser("deps", help="Show a project's dependency tree")
    p_deps.add_argument("slug")
    p_deps.add_argument("-v", "--version", help="Minecraft version")
    p_deps.add_argument("-l", "--loader")
    p_deps.add_argument("--version-id")
    p_deps.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_deps.add_argument("--depth", type=int, default=5)

    p_why = sub.add_parser("why", help="Show which installed mod requires a project")
    p_why.add_argument("target")
    p_why.add_argument("-d", "--dir", default=".")

    p_doctor = sub.add_parser("doctor", help="Diagnose configuration and connectivity")
    p_doctor.add_argument("-d", "--dest", help="Check this destination directory")

    p_unp = sub.add_parser("unpack", help="Unpack a .mrpack or .pluginpack archive")
    p_unp.add_argument("filepath")
    p_unp.add_argument("-d", "--dest", default=".")
    p_unp.add_argument("--side", choices=["client", "server", "both"],
                       help="Override auto-detected instance side")

    p_instance = sub.add_parser("instance", help="Detect or initialize client/server/proxy instances")
    inst_sub = p_instance.add_subparsers(dest="instance_command")
    p_inst_detect = inst_sub.add_parser("detect", help="Statically classify an instance directory")
    p_inst_detect.add_argument("-d", "--dir", default=".")
    p_inst_init = inst_sub.add_parser("init", help="Create a static instance skeleton")
    p_inst_init.add_argument("-d", "--dir", default=".")
    p_inst_init.add_argument("--kind", choices=["client", "server", "proxy"], default="server")
    p_inst_init.add_argument("--loader", help="Loader name, e.g. paper, fabric, velocity")
    p_inst_init.add_argument("--name")
    p_inst_init.add_argument("--ready", dest="placeholder", action="store_false",
                             help="Mark as ready instead of placeholder")
    p_inst_init.add_argument("--force", action="store_true")

    p_pack = sub.add_parser("pack", help="Declarative pack management (pack.toml + pack.lock)")
    pack_sub = p_pack.add_subparsers(dest="pack_command")
    p_pk_init = pack_sub.add_parser("init", help="Initialize pack.toml")
    p_pk_init.add_argument("name", nargs="?")
    p_pk_init.add_argument("-a", "--author")
    p_pk_init.add_argument("-v", "--version", help="Minecraft version")
    p_pk_init.add_argument("-l", "--loader")
    p_pk_init.add_argument("--type", dest="pack_type", choices=["modpack", "pluginpack"],
                           default="modpack")
    p_pk_init.add_argument("--summary")

    p_pk_add = pack_sub.add_parser("add", help="Add a mod or local datapack")
    p_pk_add.add_argument("slug")
    p_pk_add.add_argument("-s", "--source", default="modrinth",
                          choices=["modrinth", "curseforge", "github", "local"])
    p_pk_add.add_argument("-v", "--version", help="Pin a version/tag/path")
    p_pk_add.add_argument("--pin", action="store_true", help="Resolve and pin the current version")
    p_pk_add.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_pk_add.add_argument("--datapack", action="store_true", help="Add a local datapack zip")

    p_pk_rm = pack_sub.add_parser("remove", help="Remove a mod safely")
    p_pk_rm.add_argument("slug")
    p_pk_rm.add_argument("--keep-files", action="store_true")
    p_pk_rm.add_argument("-y", "--yes", action="store_true")

    p_pk_lock = pack_sub.add_parser("lock", help="Resolve and write pack.lock")
    p_pk_lock.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_pk_lock.add_argument("-R", "--auto-resolve", action="store_true")

    p_pk_sync = pack_sub.add_parser("sync", help="Resolve, download, and prune an instance")
    p_pk_sync.add_argument("-d", "--dest")
    p_pk_sync.add_argument("-R", "--auto-resolve", action="store_true")
    p_pk_sync.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_pk_sync.add_argument("-j", "--jobs", type=int)
    p_pk_sync.add_argument("--no-prune", dest="prune", action="store_false")

    p_pk_out = pack_sub.add_parser("outdated", help="Compare pack.lock with latest versions")
    p_pk_out.add_argument("--channel", choices=["release", "beta", "alpha"])

    p_pk_upd = pack_sub.add_parser("update", help="Re-resolve latest versions and sync")
    p_pk_upd.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_pk_upd.add_argument("-j", "--jobs", type=int)
    p_pk_upd.add_argument("--unpin", action="store_true")

    p_pk_list = pack_sub.add_parser("list", help="List declared mods and locked versions")

    p_pk_exp = pack_sub.add_parser("export", help="Build .mrpack or .pluginpack")
    p_pk_exp.add_argument("-f", "--format", default="mrpack",
                          choices=["mrpack", "pluginpack"])
    p_pk_exp.add_argument("-o", "--output")
    p_pk_exp.add_argument("--allow-unhashed", action="store_true")
    p_pk_exp.add_argument("--channel", choices=["release", "beta", "alpha"])
    p_pk_exp.add_argument("--offline", action="store_true")

    p_pk_val = pack_sub.add_parser("validate", help="Validate manifest, files, and lock")
    p_pk_val.add_argument("--offline", action="store_true")

    p_pk_imp = pack_sub.add_parser("import", help="Import .mrpack/.pluginpack/directory/URL")
    p_pk_imp.add_argument("source")
    p_pk_imp.add_argument("-f", "--force", action="store_true")
    p_pk_imp.add_argument("--name", help="Override pack name")
    p_pk_imp.add_argument("--pack-version", help="Override pack version")
    p_pk_imp.add_argument("--game-version", help="Override Minecraft version")
    p_pk_imp.add_argument("--loader", help="Override loader")

    p_pk_credits = pack_sub.add_parser("credits", help="Generate attribution for the pack")
    p_pk_credits.add_argument("--format", choices=["md", "json", "text"], default="md")
    p_pk_credits.add_argument("--offline", action="store_true")

    p_pk_licenses = pack_sub.add_parser("licenses", help="Group declared projects by license")
    p_pk_licenses.add_argument("--offline", action="store_true")

    p_pk_audit = pack_sub.add_parser("audit", help="Check pins, licenses, sides, and dependencies")
    p_pk_audit.add_argument("--offline", action="store_true")
    p_pk_audit.add_argument("--strict", action="store_true")

    p_auth = sub.add_parser("auth", help="Manage the Modrinth API token")
    auth_sub = p_auth.add_subparsers(dest="auth_command")
    p_auth_login = auth_sub.add_parser("login", help="Validate and save a token")
    p_auth_login.add_argument("--token", help="Token (defaults to MODRINTH_TOKEN or a hidden prompt)")
    auth_sub.add_parser("status", help="Show authentication status")
    auth_sub.add_parser("whoami", help="Print the authenticated username")
    auth_sub.add_parser("logout", help="Remove the saved token")

    p_sync = sub.add_parser("sync-description", help="PATCH a project body from a file")
    p_sync.add_argument("project")
    p_sync.add_argument("file")
    p_sync.add_argument("--dry-run", action="store_true")

    p_proj = sub.add_parser("project", help="Create or update project metadata")
    proj_sub = p_proj.add_subparsers(dest="project_command")
    p_proj_create = proj_sub.add_parser("create", help="Create a new project")
    p_proj_create.add_argument("--name", required=True)
    p_proj_create.add_argument("--slug", required=True)
    p_proj_create.add_argument("--summary")
    p_proj_create.add_argument("--description")
    p_proj_create.add_argument("--body-file")
    p_proj_create.add_argument("--icon")
    p_proj_create.add_argument("--type", dest="project_type",
                               choices=["mod", "plugin", "datapack", "modpack", "resourcepack", "shader"])
    p_proj_create.add_argument("--license", dest="license_id")
    p_proj_create.add_argument("--client-side", choices=["required", "optional", "unsupported"])
    p_proj_create.add_argument("--server-side", choices=["required", "optional", "unsupported"])
    p_proj_create.add_argument("--category", action="append", default=[])
    p_proj_update = proj_sub.add_parser("update", help="PATCH project metadata")
    p_proj_update.add_argument("project")
    p_proj_update.add_argument("--title")
    p_proj_update.add_argument("--description")
    p_proj_update.add_argument("--slug")
    p_proj_update.add_argument("--status", choices=["approved", "archived", "draft",
                                                    "rejected", "processing", "withheld",
                                                    "scheduled", "private", "unlisted"])
    p_proj_update.add_argument("--body-file")
    p_proj_update.add_argument("--icon")
    p_proj_update.add_argument("--license", dest="license_id")
    p_proj_update.add_argument("--issues-url")
    p_proj_update.add_argument("--source-url")
    p_proj_update.add_argument("--wiki-url")
    p_proj_update.add_argument("--discord-url")
    p_proj_update.add_argument("--category", action="append", default=[])
    p_proj_update.add_argument("--client-side", choices=["required", "optional", "unsupported"])
    p_proj_update.add_argument("--server-side", choices=["required", "optional", "unsupported"])

    p_ver = sub.add_parser("version", help="Upload a version and its files")
    ver_sub = p_ver.add_subparsers(dest="version_command")
    p_ver_up = ver_sub.add_parser("upload", help="Create a version and upload files")
    p_ver_up.add_argument("project")
    p_ver_up.add_argument("files", nargs="+")
    p_ver_up.add_argument("--name", required=True)
    p_ver_up.add_argument("--version-number", required=True)
    p_ver_up.add_argument("--changelog", default="")
    p_ver_up.add_argument("--changelog-file")
    p_ver_up.add_argument("--game-version", action="append", default=[])
    p_ver_up.add_argument("--loader", action="append", default=[])
    p_ver_up.add_argument("--version-type", default="release",
                          choices=["release", "beta", "alpha"])
    p_ver_up.add_argument("--featured", action="store_true")
    p_ver_up.add_argument("--status", default="listed", choices=["listed", "archived", "draft"])
    p_ver_up.add_argument("--dependency", action="append", default=[],
                          help="project_id:version_id:required|optional|incompatible")
    p_ver_up.add_argument("--dry-run", action="store_true")

    p_gal = sub.add_parser("gallery", help="Manage project gallery images")
    gal_sub = p_gal.add_subparsers(dest="gallery_command")
    p_gal_list = gal_sub.add_parser("list", help="List gallery images")
    p_gal_list.add_argument("project")
    p_gal_add = gal_sub.add_parser("add", help="Upload a gallery image")
    p_gal_add.add_argument("project")
    p_gal_add.add_argument("image")
    p_gal_add.add_argument("--title")
    p_gal_add.add_argument("--description")
    p_gal_add.add_argument("--featured", action="store_true")
    p_gal_rm = gal_sub.add_parser("remove", help="Delete a gallery image")
    p_gal_rm.add_argument("project")
    p_gal_rm.add_argument("image_id")

    p_notif = sub.add_parser("notifications", help="List notifications")
    p_notif.add_argument("--mark-read", action="store_true")
    p_notif.add_argument("--id", action="append", default=[])

    p_follow = sub.add_parser("follow", help="Follow a project or user")
    p_follow.add_argument("target_type", choices=["project", "user"])
    p_follow.add_argument("identifier")
    p_follow.add_argument("--undo", action="store_true")

    return parser


def _extract_value_flag(argv: List[str], flag: str) -> Optional[str]:
    value = None
    for i, arg in enumerate(list(argv)):
        if arg == flag and i + 1 < len(argv):
            value = argv[i + 1]
            del argv[i:i + 2]
            break
        if arg.startswith(flag + "="):
            value = arg.split("=", 1)[1]
            argv.remove(arg)
            break
    return value


def main(argv: Optional[Sequence[str]] = None) -> None:
    global JSON_OUTPUT, USE_CACHE

    args_list = list(sys.argv[1:] if argv is None else argv)
    # A CLI invocation must not inherit flags from a previous in-process call.
    JSON_OUTPUT = False
    USE_CACHE = True

    if "--json" in args_list:
        JSON_OUTPUT = True
        args_list.remove("--json")
    if "--no-cache" in args_list:
        USE_CACHE = False
        args_list.remove("--no-cache")
    cache_dir = _extract_value_flag(args_list, "--cache-dir")
    if cache_dir:
        CACHE.cache_dir = os.path.abspath(os.path.expanduser(cache_dir))

    parser = build_parser()
    args = parser.parse_args(args_list)

    if not args.command:
        parser.print_help()
        return

    if args.command == "init":
        init_config()
        return

    if args.command == "cache":
        status = CACHE.status()
        if args.action == "status":
            if JSON_OUTPUT:
                emit_json(status)
            else:
                print(f"Cache Directory: {status['cache_dir']}")
                print(f"Cached Files:    {status['cached_files']}")
                print(f"Total Size:      {status['total_size_mb']} MB "
                      f"({status['total_size_bytes']:,} bytes)")
        else:
            count = CACHE.clear()
            if JSON_OUTPUT:
                emit_json({"cleared_files": count})
            else:
                print(f"Cleared {count} cached files.")
        return

    cfg = load_config()
    env_version = os.environ.get("MODRINTH_VERSION") or cfg.get("version")
    env_loader = os.environ.get("MODRINTH_LOADER") or cfg.get("loader")
    env_dest = os.environ.get("MODRINTH_DEST") or cfg.get("dest")
    jobs = int(getattr(args, "jobs", None) or cfg.get("jobs") or JOBS)

    if getattr(args, "version", None) is None and env_version:
        if args.command in ("search", "random"):
            args.version = [env_version]
        elif args.command in ("download", "install", "upgrade", "upgrade-all", "deps") or (
                args.command == "pack" and getattr(args, "pack_command", None) == "init"):
            args.version = env_version
    if getattr(args, "loader", None) is None and env_loader:
        if args.command in ("search", "random"):
            args.loader = [env_loader]
        elif args.command in ("download", "install", "upgrade", "upgrade-all", "deps") or (
                args.command == "pack" and getattr(args, "pack_command", None) == "init"):
            args.loader = env_loader
    if getattr(args, "dest", None) is None and env_dest and args.command in ("download", "install"):
        args.dest = env_dest

    if args.command == "search":
        search_projects(args.query, args.type, args.version, args.loader, args.category,
                        args.limit, args.offset, args.sort, args.author, args.license_id,
                        args.client_side, args.server_side, args.open_source, args.open_browser)
    elif args.command == "tags":
        list_tags(args.kind)
    elif args.command == "random":
        random_project(args.type, args.version, args.loader, args.category, args.author)
    elif args.command == "info":
        project_info(args.slug, args.get_property)
    elif args.command == "versions":
        list_versions(args.slug, args.game_version, args.loader, args.channel, args.limit)
    elif args.command == "changelog":
        show_changelog(args.slug, args.count, args.version, args.game_version)
    elif args.command == "inspect":
        inspect_target(args.target_type, args.identifier)
    elif args.command == "download":
        results = download_project(args.slugs, args.dest, args.version, args.loader,
                                   args.auto_resolve, args.version_id, args.version_number,
                                   args.channel, args.file_name, jobs=jobs, side=args.side)
        if not results or not all(r.get("ok") for r in results):
            raise SystemExit(1)
    elif args.command == "install":
        if not os.path.exists(args.filepath):
            eprint(f"Error: File '{args.filepath}' not found.")
            raise SystemExit(1)
        with open(args.filepath, "r", encoding="utf-8") as fh:
            slugs = [line.strip() for line in fh if line.strip() and not line.startswith("#")]
        results = download_project(slugs, args.dest, args.version, args.loader,
                                   args.auto_resolve, channel=args.channel, jobs=jobs)
        if not results or not all(r.get("ok") for r in results):
            raise SystemExit(1)
    elif args.command == "upgrade":
        result = upgrade_single_file(args.file, args.version, args.loader, args.yes, args.channel)
        if not result.get("ok"):
            raise SystemExit(1)
    elif args.command == "upgrade-all":
        results = upgrade_all_in_directory(args.dir, args.version, args.loader, args.yes, args.channel)
        if any(not r.get("ok") for r in results):
            raise SystemExit(1)
    elif args.command == "scan":
        scan_directory(args.dir)
    elif args.command == "list":
        list_installed(args.dir)
    elif args.command == "remove":
        removed = remove_installed(args.dir, args.target, args.yes, args.all_matches)
        if not removed:
            raise SystemExit(1)
    elif args.command == "deps":
        dependency_tree(args.slug, args.version, args.loader, args.version_id,
                        args.channel, args.depth)
    elif args.command == "why":
        why_installed(args.dir, args.target)
    elif args.command == "doctor":
        checks = doctor(args.dest)
        if any(not c["ok"] and c["level"] == "error" for c in checks):
            raise SystemExit(1)
    elif args.command == "unpack":
        if not unpack_pack(args.filepath, args.dest, args.side):
            raise SystemExit(1)
    elif args.command == "instance":
        if not args.instance_command:
            p_instance.print_help()
            return
        if args.instance_command == "detect":
            print_instance(detect_instance(args.dir))
        else:
            info = init_instance(args.dir, args.kind, args.placeholder,
                                 args.loader, args.name, args.force)
            if not info.get("ok", True):
                raise SystemExit(1)
    elif args.command == "pack":
        if not args.pack_command:
            p_pack.print_help()
            return
        pm = PackManager()
        try:
            if args.pack_command == "init":
                pm.init(args.name, args.author, args.version, args.loader,
                        args.pack_type, args.summary)
            elif args.pack_command == "add":
                pm.add(args.slug, args.source, args.version, args.pin,
                       args.channel, args.datapack)
            elif args.pack_command == "remove":
                pm.remove(args.slug, not args.keep_files, args.yes)
            elif args.pack_command == "lock":
                result = pm.lock(args.channel, args.auto_resolve)
                if result.get("ok") is False:
                    raise SystemExit(1)
            elif args.pack_command == "sync":
                result = pm.sync(args.dest, args.auto_resolve, jobs,
                                 args.channel, args.prune)
                if not result.get("ok"):
                    raise SystemExit(1)
            elif args.pack_command == "outdated":
                pm.outdated(args.channel)
            elif args.pack_command == "update":
                result = pm.update(args.channel, jobs, args.unpin)
                if not result.get("ok"):
                    raise SystemExit(1)
            elif args.pack_command == "list":
                pm.list()
            elif args.pack_command == "export":
                result = pm.export(args.format, args.output, True,
                                   args.allow_unhashed, args.channel, args.offline)
                if not result.get("ok"):
                    raise SystemExit(1)
            elif args.pack_command == "validate":
                issues = pm.validate(args.offline)
                if any(issue["level"] == "error" for issue in issues):
                    raise SystemExit(1)
            elif args.pack_command == "import":
                result = PackImporter(pm.pack_file).import_pack(
                    args.source, args.force, args.name, args.pack_version,
                    args.game_version, args.loader)
                if not result.get("ok"):
                    raise SystemExit(1)
            elif args.pack_command == "credits":
                pack_credits(pm, args.format, args.offline)
            elif args.pack_command == "licenses":
                pack_licenses(pm, args.offline)
            elif args.pack_command == "audit":
                issues = pack_audit(pm, args.offline, args.strict)
                if any(i["level"] == "error" for i in issues) or (
                        args.strict and any(i["level"] == "warn" for i in issues)):
                    raise SystemExit(1)
        except ValueError as exc:
            eprint(f"Error: {exc}")
            raise SystemExit(1)
    elif args.command == "auth":
        if not args.auth_command:
            p_auth.print_help()
            return
        if args.auth_command == "login":
            if not auth_login(args.token):
                raise SystemExit(1)
        elif args.auth_command == "status":
            if not auth_status().get("authenticated"):
                raise SystemExit(1)
        elif args.auth_command == "whoami":
            user = auth_whoami()
            if not user:
                raise SystemExit(1)
            if JSON_OUTPUT:
                emit_json(user)
            else:
                print(user.get("username"))
        elif args.auth_command == "logout":
            auth_logout()
    elif args.command == "sync-description":
        if not sync_description(args.project, args.file, args.dry_run).get("ok"):
            raise SystemExit(1)
    elif args.command == "project":
        if not args.project_command:
            p_proj.print_help()
            return
        if args.project_command == "create":
            fields = {
                "name": args.name, "slug": args.slug, "summary": args.summary,
                "description": args.description, "project_type": args.project_type,
                "license_id": args.license_id, "client_side": args.client_side,
                "server_side": args.server_side,
            }
            if args.category:
                fields["categories"] = args.category
            if not project_create(fields, args.body_file, args.icon).get("ok"):
                raise SystemExit(1)
        else:
            fields = {
                "title": args.title, "description": args.description, "slug": args.slug,
                "status": args.status, "license_id": args.license_id,
                "issues_url": args.issues_url, "source_url": args.source_url,
                "wiki_url": args.wiki_url, "discord_url": args.discord_url,
                "client_side": args.client_side, "server_side": args.server_side,
            }
            if args.category:
                fields["categories"] = args.category
            if not project_update(args.project, fields, args.body_file, args.icon).get("ok"):
                raise SystemExit(1)
    elif args.command == "version":
        if not args.version_command:
            p_ver.print_help()
            return
        changelog = args.changelog
        if args.changelog_file:
            if not os.path.isfile(args.changelog_file):
                eprint(f"Error: changelog '{args.changelog_file}' not found.")
                raise SystemExit(1)
            changelog = open(args.changelog_file, encoding="utf-8").read()
        dependencies = []
        for spec in args.dependency:
            parts = spec.split(":")
            if len(parts) not in (2, 3):
                eprint("Error: --dependency must be project_id:version_id[:type]")
                raise SystemExit(1)
            project_id, version_id = parts[0], parts[1]
            dep_type = parts[2] if len(parts) == 3 else "required"
            dependencies.append({"project_id": project_id or None,
                                 "version_id": version_id or None,
                                 "dependency_type": dep_type})
        if not upload_version(args.project, args.files, args.name, args.version_number,
                              changelog, args.game_version, args.loader, args.version_type,
                              args.featured, args.status, dependencies, args.dry_run).get("ok"):
            raise SystemExit(1)
    elif args.command == "gallery":
        if not args.gallery_command:
            p_gal.print_help()
            return
        if args.gallery_command == "list":
            gallery_list(args.project)
        elif args.gallery_command == "add":
            if not gallery_add(args.project, args.image, args.title,
                               args.description, args.featured).get("ok"):
                raise SystemExit(1)
        else:
            if not gallery_remove(args.project, args.image_id).get("ok"):
                raise SystemExit(1)
    elif args.command == "notifications":
        list_notifications(args.mark_read, args.id or None)
    elif args.command == "follow":
        try:
            if not follow_target(args.target_type, args.identifier, args.undo).get("ok"):
                raise SystemExit(1)
        except ValueError as exc:
            eprint(f"Error: {exc}")
            raise SystemExit(1)


if __name__ == "__main__":
    main()
