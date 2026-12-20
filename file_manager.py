#!/usr/bin/env python3
"""v2 agent.file implementation matching Komari Go agent schema."""

import os
import platform
import shutil
import stat
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

_PENDING_UPLOADS: Dict[str, str] = {}
_MAX_SEARCH_RESULTS = 200
_MAX_CONTENT_SCAN_BYTES = 2 * 1024 * 1024


def _parse_octal_mode(mode: Any, fallback: Optional[int]) -> Optional[int]:
    if mode is None or str(mode).strip() == "":
        return fallback
    parsed = int(str(mode).strip(), 8)
    if parsed < 0 or parsed > 0o7777:
        raise ValueError(f"invalid mode: {mode}")
    return parsed


def _format_symbolic_mode(st: os.stat_result, is_symlink: bool) -> str:
    mode = st.st_mode
    if stat.S_ISDIR(mode):
        type_char = "d"
    elif is_symlink:
        type_char = "l"
    else:
        type_char = "-"
    sticky = bool(mode & 0o1000)
    perms = "".join([
        "r" if (mode & 0o400) else "-",
        "w" if (mode & 0o200) else "-",
        "x" if (mode & 0o100) else "-",
        "r" if (mode & 0o040) else "-",
        "w" if (mode & 0o020) else "-",
        "x" if (mode & 0o010) else "-",
        "r" if (mode & 0o004) else "-",
        "w" if (mode & 0o002) else "-",
        "x" if (mode & 0o001) else "-",
    ])
    return type_char + ("t" if sticky else "") + perms


def _format_entry(entry_path: str, st: os.stat_result, lstat_res: os.stat_result, target: str = "") -> Dict[str, Any]:
    is_symlink = stat.S_ISLNK(lstat_res.st_mode)
    is_dir = stat.S_ISDIR(st.st_mode)
    mode_octal = f"{st.st_mode & 0o777:04o}"
    uid = getattr(st, "st_uid", 0)
    gid = getattr(st, "st_gid", 0)
    modified_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    entry: Dict[str, Any] = {
        "gid": gid,
        "group": "root" if gid == 0 else str(gid),
        "is_dir": is_dir,
        "is_symlink": is_symlink,
        "mode": _format_symbolic_mode(st, is_symlink),
        "mode_octal": mode_octal,
        "modified_at": modified_at,
        "name": os.path.basename(entry_path) or entry_path,
        "owner": "root" if uid == 0 else str(uid),
        "path": entry_path,
        "size": st.st_size,
        "uid": uid,
    }
    if is_symlink and target:
        entry["target"] = target
    return entry


def _stat_path(target_path: str) -> Dict[str, Any]:
    target = os.path.abspath(str(target_path or ""))
    lstat_res = os.lstat(target)
    st = lstat_res
    link_target = ""
    if stat.S_ISLNK(lstat_res.st_mode):
        try:
            link_target = os.readlink(target)
        except OSError:
            pass
        try:
            st = os.stat(target)
        except OSError:
            pass
    return _format_entry(target, st, lstat_res, link_target)


def _list_roots() -> Dict[str, List[str]]:
    if platform.system() == "Windows":
        roots = []
        for code in range(65, 91):
            drive = f"{chr(code)}:\\"
            if os.path.exists(drive):
                roots.append(drive)
        return {"roots": roots}
    return {"roots": ["/"]}


def _list_dir(dir_path: str) -> List[Dict[str, Any]]:
    target = os.path.abspath(str(dir_path or "/"))
    entries: List[Dict[str, Any]] = []
    with os.scandir(target) as it:
        for d in it:
            try:
                entries.append(_stat_path(d.path))
            except OSError:
                continue
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return entries



def _move_path(source: str, destination: str) -> Dict[str, str]:
    src = os.path.abspath(str(source or ""))
    dst = os.path.abspath(str(destination or ""))
    os.makedirs(os.path.dirname(dst) or "/", exist_ok=True)
    shutil.move(src, dst)
    return {"source": src, "destination": dst}


def _search_files(root_path: str, query: str, search_content: bool) -> List[Dict[str, Any]]:
    root = os.path.abspath(str(root_path or "/"))
    needle = str(query or "").lower()
    if not needle:
        return []
    results: List[Dict[str, Any]] = []
    stack = [root]
    while stack and len(results) < _MAX_SEARCH_RESULTS:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for d in it:
                    if len(results) >= _MAX_SEARCH_RESULTS:
                        break
                    matched = needle in d.name.lower()
                    if d.is_dir(follow_symlinks=False):
                        stack.append(d.path)
                    elif not matched and search_content and d.is_file(follow_symlinks=False):
                        try:
                            if d.stat(follow_symlinks=False).st_size <= _MAX_CONTENT_SCAN_BYTES:
                                with open(d.path, "rb") as f:
                                    raw = f.read()
                                if b"\x00" not in raw and needle in raw.decode("utf-8", errors="ignore").lower():
                                    matched = True
                        except OSError:
                            pass
                    if matched:
                        try:
                            results.append(_stat_path(d.path))
                        except OSError:
                            pass
        except OSError:
            continue
    return results


def _transfer_url(config: Dict[str, Any], transfer_id: str) -> str:
    return f"{config['http_server']}/api/clients/transfer/{quote(transfer_id, safe='')}?token={quote(config['token'], safe='')}"


async def _download_stream(args: Dict[str, Any], config: Dict[str, Any], session: Any, headers_fn: Any) -> Dict[str, int]:
    transfer_id = str(args.get("transfer_id") or "").strip()
    transfer_token = str(args.get("transfer_token") or "").strip()
    file_path = os.path.abspath(str(args.get("path") or ""))
    offset = max(0, int(args.get("offset") or 0))
    length = max(0, int(args.get("length") or 0))
    if not transfer_id or not transfer_token:
        raise ValueError("download_stream: missing transfer_id or transfer_token")

    with open(file_path, "rb") as f:
        f.seek(offset)
        data = f.read(length) if length > 0 else b""

    headers = {
        **headers_fn(config),
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(data)),
        "X-Komari-Transfer-Token": transfer_token,
        "X-Komari-Transfer-Offset": str(offset),
        "X-Komari-Transfer-Length": str(length),
    }
    url = _transfer_url(config, transfer_id)
    async with session.post(url, data=data, headers=headers) as resp:
        if resp.status >= 400:
            text = await resp.text()
            raise RuntimeError(f"download_stream HTTP {resp.status}: {text}")
    return {"sent": len(data), "offset": offset}


async def _upload_stream(args: Dict[str, Any], config: Dict[str, Any], session: Any, headers_fn: Any) -> Dict[str, Any]:
    transfer_id = str(args.get("transfer_id") or "").strip()
    transfer_token = str(args.get("transfer_token") or "").strip()
    upload_id = str(args.get("upload_id") or "").strip()
    target_path = os.path.abspath(str(args.get("path") or ""))
    offset = max(0, int(args.get("offset") or 0))
    if not transfer_id or not transfer_token or not upload_id:
        raise ValueError("upload_stream: missing transfer_id, transfer_token or upload_id")

    tmp_path = _PENDING_UPLOADS.get(upload_id)
    if not tmp_path:
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in upload_id)
        tmp_path = os.path.join(tempfile.gettempdir(), f"komari-upload-{safe_id}.part")
        _PENDING_UPLOADS[upload_id] = tmp_path

    headers = {
        **headers_fn(config),
        "X-Komari-Transfer-Token": transfer_token,
        "X-Komari-Transfer-Offset": str(offset),
    }
    url = _transfer_url(config, transfer_id)
    async with session.post(url, headers=headers) as resp:
        if resp.status >= 400:
            text = await resp.text()
            raise RuntimeError(f"upload_stream HTTP {resp.status}: {text}")
        chunk = await resp.read()

    mode = "wb+" if offset == 0 or not os.path.exists(tmp_path) else "rb+"
    with open(tmp_path, mode) as f:
        f.seek(offset)
        f.write(chunk)
    return {"received": len(chunk), "offset": offset, "path": target_path}


async def execute_file_op(op: str, args: Dict[str, Any], config: Dict[str, Any], session: Any, headers_fn: Any) -> Any:
    a = args or {}
    if op == "list_roots":
        return _list_roots()
    if op == "list":
        return _list_dir(a.get("path", "/"))
    if op == "stat":
        return _stat_path(a.get("path", ""))
    if op == "create":
        target = os.path.abspath(str(a.get("path") or ""))
        os.makedirs(os.path.dirname(target) or "/", exist_ok=True)
        with open(target, "wb"):
            pass
        return _stat_path(target)
    if op == "mkdir":
        target = os.path.abspath(str(a.get("path") or ""))
        mode = _parse_octal_mode(a.get("mode"), 0o755)
        os.makedirs(target, exist_ok=True)
        if mode is not None and platform.system() != "Windows":
            os.chmod(target, mode)
        return _stat_path(target)
    if op == "delete":
        target = os.path.abspath(str(a.get("path") or ""))
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
        return {"deleted": target}
    if op == "move":
        return _move_path(a.get("source", ""), a.get("destination", ""))
    if op == "copy":
        src = os.path.abspath(str(a.get("source") or ""))
        dst = os.path.abspath(str(a.get("destination") or ""))
        os.makedirs(os.path.dirname(dst) or "/", exist_ok=True)
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        return {"source": src, "destination": dst}
    if op == "chmod":
        target = os.path.abspath(str(a.get("path") or ""))
        mode = _parse_octal_mode(a.get("mode"), None)
        if mode is None:
            raise ValueError("chmod: mode is required")
        os.chmod(target, mode)
        return _stat_path(target)
    if op == "chown":
        target = os.path.abspath(str(a.get("path") or ""))
        st = os.stat(target)
        uid = int(a["uid"]) if a.get("uid") is not None else st.st_uid
        gid = int(a["gid"]) if a.get("gid") is not None else st.st_gid
        os.chown(target, uid, gid)
        return _stat_path(target)
    if op == "search":
        return _search_files(a.get("path", "/"), a.get("query", ""), bool(a.get("content")))
    if op == "download_stream":
        return await _download_stream(a, config, session, headers_fn)
    if op == "upload_stream":
        return await _upload_stream(a, config, session, headers_fn)
    if op == "upload_commit":
        upload_id = str(a.get("upload_id") or "").strip()
        target = os.path.abspath(str(a.get("path") or ""))
        tmp_path = _PENDING_UPLOADS.pop(upload_id, None)
        if not tmp_path:
            raise ValueError(f"upload_commit: unknown upload_id {upload_id}")
        _move_path(tmp_path, target)
        return _stat_path(target)
    if op == "upload_cancel":
        upload_id = str(a.get("upload_id") or "").strip()
        tmp_path = _PENDING_UPLOADS.pop(upload_id, None)
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return {"cancelled": True}
    raise ValueError(f"unsupported file operation: {op}")
