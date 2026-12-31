"""最终方案 §25/§26/§27/§32：Asset Graph + Asset Library —— 素材统一管线。

§25 Asset Graph：每个素材统一成同一种 Asset（本地/Stock/AI 生成/上传无差别）：
    {asset_id, type, source, source_id, source_page, creator, file, width,
     height, duration, tags, description, commercial_status, license_note,
     created_at, content_hash}

§26 Asset Library：storage/assets/{local,generated,stock,thumbnails}——
    上传不再塞进 project/input，项目只保存 Asset Reference（同一素材
    多项目复用）。上传链：MIME/magic bytes 检查 → ffprobe/image probe →
    缩略图 → 内容 hash → Asset Metadata → Library。

§27 支持格式：视频 mp4/mov/mkv/webm/avi(m4v)；图片 jpg/jpeg/png/webp。
    导入自动检测尺寸/方向/时长/帧率/含音频/编码。

§32 Commercial Resolver：CLEAR/UNKNOWN/REVIEW/BLOCKED；UNKNOWN≠CLEAR；
    用户自己的素材 = source:user + USER_SUPPLIED（用户承担权利）。

持久化：storage/assets/catalog.json（Library 级台账）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote

from loguru import logger

from video_director import config
from video_director.storage_durability import atomic_replace

_CATALOG_THREAD_LOCK = threading.RLock()
_CATALOG_LOCK_STATE = threading.local()

#: §26 目录结构（storage/assets 四子目录）
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

#: §27 支持格式白名单（上传校验用；.bmp 老库兼容但新上传拒绝——§27 原文四格式）
UPLOAD_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
UPLOAD_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

#: §32 Commercial 状态
CLEAR = "CLEAR"
UNKNOWN = "UNKNOWN"
REVIEW = "REVIEW"
BLOCKED = "BLOCKED"
USER_SUPPLIED = "USER_SUPPLIED"

#: MIME 白名单（§26 文件安全检查第一层）
MIME_WHITELIST = {
    "video/mp4", "video/quicktime", "video/x-matroska", "video/webm",
    "video/x-msvideo", "image/jpeg", "image/png", "image/webp",
}

#: magic bytes 指纹（§26 第二层：扩展名可伪造，文件头不可）
_MAGIC = [
    (b"\x00\x00\x00", "mp4/mov", 0),          # ftyp 在偏移 4，前 3 字节为长度
    (b"\x1a\x45\xdf\xa3", "mkv/webm", 0),
    (b"RIFF", "avi/webm", 0),
    (b"\xff\xd8\xff", "jpeg", 0),
    (b"\x89PNG\r\n\x1a\n", "png", 0),
    (b"RI....", "webp", 0),                    # RIFF....WEBP（RIFF 容器）
]


class AssetLibraryError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"[{code}] {message}")


# ---------------------------------------------------------------------------
# §26 目录与台账
# ---------------------------------------------------------------------------

def _is_library_redirect(path: Path) -> bool:
    """Detect symlinks and Windows reparse points without following them."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AssetLibraryError(
            "ASSET_PATH_INVALID", f"无法安全检查素材库路径 {path}：{exc}"
        ) from exc
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(metadata, "st_file_attributes", 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _ensure_library_path_has_no_redirects(path: Path) -> None:
    """Reject redirected ancestors (including Windows junctions) before access."""
    absolute = Path(os.path.abspath(os.fspath(path)))
    if not absolute.anchor:
        raise AssetLibraryError(
            "ASSET_PATH_INVALID", f"素材库路径无法规范化：{path}"
        )
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if _is_library_redirect(current):
            raise AssetLibraryError(
                "ASSET_PATH_INVALID",
                f"素材库路径不能经过符号链接或 Windows reparse point：{current}",
            )


def library_root() -> Path:
    """storage/assets/（Library 根）；拒绝符号链接和 Windows reparse point。"""
    storage = config.composer_storage_root()
    _ensure_library_path_has_no_redirects(storage)
    try:
        storage.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AssetLibraryError("ASSET_PATH_INVALID", f"项目存储根目录无法安全创建：{exc}") from exc
    _ensure_library_path_has_no_redirects(storage)
    if not storage.is_dir():
        raise AssetLibraryError("ASSET_PATH_INVALID", "项目存储根目录不是可信的普通目录")

    p = storage / "assets"
    _ensure_library_path_has_no_redirects(p)
    try:
        p.mkdir()
    except FileExistsError:
        _ensure_library_path_has_no_redirects(p)
        if not p.is_dir():
            raise AssetLibraryError("ASSET_PATH_INVALID", "素材库根目录不是可信的普通目录")
    except OSError as exc:
        raise AssetLibraryError("ASSET_PATH_INVALID", f"素材库根目录无法安全创建：{exc}") from exc
    _ensure_library_path_has_no_redirects(p)
    if not p.is_dir():
        raise AssetLibraryError("ASSET_PATH_INVALID", "素材库根目录不是可信的普通目录")
    return p


def _ensure_library_subdir(root: Path, name: str) -> Path:
    path = root / name
    _ensure_library_path_has_no_redirects(path)
    try:
        path.mkdir()
    except FileExistsError:
        _ensure_library_path_has_no_redirects(path)
        if not path.is_dir():
            raise AssetLibraryError("ASSET_PATH_INVALID", f"素材库 {name} 分区不是可信的普通目录")
    except OSError as exc:
        raise AssetLibraryError("ASSET_PATH_INVALID", f"素材库 {name} 分区无法安全创建：{exc}") from exc
    _ensure_library_path_has_no_redirects(path)
    if not path.is_dir():
        raise AssetLibraryError("ASSET_PATH_INVALID", f"素材库 {name} 分区不是可信的普通目录")
    return path


def _catalog_path() -> Path:
    return library_root() / "catalog.json"


def _ensure_dirs() -> None:
    root = library_root()
    for sub in ("local", "generated", "stock", "thumbnails"):
        _ensure_library_subdir(root, sub)


_ASSET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")


def _validated_asset_payload_path(asset_id: str, entry: dict) -> Path:
    """Resolve only regular payload files owned by this Asset inside Library zones.

    Catalog JSON is mutable data, not an authority to unlink arbitrary paths.
    """
    if not isinstance(asset_id, str) or not _ASSET_ID_RE.fullmatch(asset_id):
        raise AssetLibraryError("ASSET_PATH_INVALID", "素材 ID 格式非法，已拒绝删除")
    raw_path = entry.get("file") if isinstance(entry, dict) else None
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AssetLibraryError("ASSET_PATH_INVALID", "素材文件路径缺失，已拒绝删除")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise AssetLibraryError("ASSET_PATH_INVALID", "素材文件路径必须是绝对路径")
    try:
        _ensure_library_path_has_no_redirects(candidate)
        root = library_root()
        _ensure_library_path_has_no_redirects(root)
        root_resolved = root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
        if candidate.is_symlink() or candidate.absolute() != resolved:
            raise AssetLibraryError("ASSET_PATH_INVALID", "素材文件路径包含符号链接或路径跳转")
        allowed = {root_resolved / zone for zone in ("local", "generated", "stock")}
        if resolved.parent not in allowed or resolved.stem != asset_id:
            raise AssetLibraryError("ASSET_PATH_INVALID", "素材文件不属于该素材 ID 的 Library 分区")
        _ensure_library_path_has_no_redirects(resolved.parent)
        if not resolved.parent.is_dir():
            raise AssetLibraryError("ASSET_PATH_INVALID", "素材分区目录不安全")
        mode = resolved.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise AssetLibraryError("ASSET_PATH_INVALID", "素材载荷不是普通文件")
        return resolved
    except AssetLibraryError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise AssetLibraryError("ASSET_PATH_INVALID", f"素材文件路径无法安全核验：{exc}") from exc


def _validated_thumbnail_path(asset_id: str) -> Path:
    if not isinstance(asset_id, str) or not _ASSET_ID_RE.fullmatch(asset_id):
        raise AssetLibraryError("ASSET_PATH_INVALID", "素材 ID 格式非法，已拒绝访问缩略图")
    root = library_root()
    thumb_dir = root / "thumbnails"
    _ensure_library_path_has_no_redirects(thumb_dir)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    _ensure_library_path_has_no_redirects(thumb_dir)
    if not thumb_dir.is_dir():
        raise AssetLibraryError("ASSET_PATH_INVALID", "缩略图目录不安全")
    thumb = thumb_dir / f"{asset_id}.jpg"
    _ensure_library_path_has_no_redirects(thumb)
    return thumb




def _asset_file_version(metadata) -> tuple:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
    )


def _require_asset_source_version(path: Path, expected_version: tuple) -> None:
    """Reject source replacement or in-place mutation during one import transaction."""
    try:
        current = _asset_file_version(path.stat())
    except OSError as exc:
        raise AssetLibraryError(
            "SOURCE_CHANGED_DURING_IMPORT", "导入期间源素材已不可读取"
        ) from exc
    if current != expected_version:
        raise AssetLibraryError(
            "SOURCE_CHANGED_DURING_IMPORT",
            "源素材在校验、探测或复制期间发生变化，拒绝登记",
        )


def _copy_asset_source_verified(
    source: Path,
    destination: Path,
    *,
    expected_content_hash: str,
    expected_source_version: tuple,
) -> None:
    """Copy one stable source snapshot and publish only a hash-verified payload."""
    parent = destination.parent
    _ensure_library_path_has_no_redirects(parent)
    _require_asset_source_version(source, expected_source_version)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".import.tmp", dir=str(parent)
    )
    temporary = Path(temporary_name)
    descriptor_open = True
    try:
        _ensure_library_path_has_no_redirects(temporary)
        digest = hashlib.sha256()
        try:
            with os.fdopen(descriptor, "wb") as output:
                descriptor_open = False
                with _open_asset_source_verified(source) as input_handle:
                    for block in iter(lambda: input_handle.read(1024 * 1024), b""):
                        digest.update(block)
                        output.write(block)
                output.flush()
                os.fsync(output.fileno())
                temporary_identity = os.fstat(output.fileno())
        except OSError as exc:
            raise AssetLibraryError(
                "SOURCE_CHANGED_DURING_IMPORT",
                f"读取或复制源素材期间发生变化：{exc}",
            ) from exc

        if digest.hexdigest()[:24] != expected_content_hash:
            raise AssetLibraryError(
                "ASSET_COPY_HASH_MISMATCH",
                "入库副本内容与已校验源素材不一致，拒绝发布",
            )

        _require_asset_source_version(source, expected_source_version)
        _ensure_library_path_has_no_redirects(parent)
        _ensure_library_path_has_no_redirects(temporary)
        current_temporary = temporary.lstat()
        if (
            not stat.S_ISREG(current_temporary.st_mode)
            or (current_temporary.st_dev, current_temporary.st_ino)
            != (temporary_identity.st_dev, temporary_identity.st_ino)
        ):
            raise AssetLibraryError(
                "ASSET_COPY_PATH_UNSAFE",
                "入库临时文件在发布前发生路径替换，拒绝发布",
            )
        _ensure_library_path_has_no_redirects(destination)
        os.replace(temporary, destination)
    except AssetLibraryError:
        raise
    except OSError as exc:
        raise AssetLibraryError("COPY_FAILED", f"素材入库失败：{exc}") from exc
    finally:
        if descriptor_open:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


@contextmanager
def _open_asset_source_verified(path: Path):
    """Open a user-selected asset and bind reads to its validated file identity.

    Source symlinks remain supported: stat/open follow the selected target, but
    the target identity and file version must remain stable for the full read.
    """
    descriptor = None
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            raise OSError("asset source is not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        descriptor = os.open(os.fspath(path), flags)
        opened = os.fstat(descriptor)
        opened_version = _asset_file_version(opened)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino == 0
            or opened_version != _asset_file_version(before)
        ):
            raise OSError("asset source changed while opening")
        current = path.stat()
        if _asset_file_version(current) != opened_version:
            raise OSError("asset source path changed while opening")

        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            yield handle
            after = os.fstat(handle.fileno())
        current = path.stat()
        if (
            _asset_file_version(after) != opened_version
            or _asset_file_version(current) != opened_version
        ):
            raise OSError("asset source changed while reading")
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _read_catalog_text_verified(path: Path) -> str:
    """Read the same regular catalog-file version validated before and after I/O."""
    _ensure_library_path_has_no_redirects(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise AssetLibraryError("CATALOG_UNSAFE", "素材台账不是普通文件")
    before_version = _asset_file_version(before)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(os.fspath(path), flags)
    try:
        opened = os.fstat(descriptor)
        opened_version = _asset_file_version(opened)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino == 0
            or opened_version != before_version
        ):
            raise AssetLibraryError(
                "CATALOG_UNSAFE", "素材台账在打开期间发生路径或文件版本变化"
            )
        _ensure_library_path_has_no_redirects(path)
        current = path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or _asset_file_version(current) != opened_version
        ):
            raise AssetLibraryError(
                "CATALOG_UNSAFE", "素材台账在读取期间发生路径或文件版本变化"
            )
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = -1
            content = handle.read()
            after = os.fstat(handle.fileno())
        _ensure_library_path_has_no_redirects(path)
        current = path.lstat()
        if (
            not stat.S_ISREG(after.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or _asset_file_version(after) != opened_version
            or _asset_file_version(current) != opened_version
        ):
            raise AssetLibraryError(
                "CATALOG_UNSAFE", "素材台账在读取期间发生路径或文件版本变化"
            )
        return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _load_catalog() -> dict:
    """读取素材台账；损坏/不可读时必须失败，绝不能伪装成空库。"""
    p = _catalog_path()
    try:
        # Preserve the catalog-specific public error code for a redirected
        # catalog leaf; ancestor redirects have already been rejected by
        # library_root() and retain ASSET_PATH_INVALID.
        if _is_library_redirect(p):
            raise AssetLibraryError(
                "CATALOG_UNSAFE", "素材台账不能是符号链接或 reparse point"
            )
        mode = p.lstat().st_mode
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise AssetLibraryError("CATALOG_UNREADABLE", f"无法检查素材台账：{exc}") from exc
    if not stat.S_ISREG(mode):
        raise AssetLibraryError("CATALOG_UNSAFE", "素材台账不是普通文件")
    try:
        data = json.loads(_read_catalog_text_verified(p))
    except json.JSONDecodeError as exc:
        raise AssetLibraryError("CATALOG_CORRUPT", f"素材台账 JSON 已损坏：{exc}") from exc
    except OSError as exc:
        raise AssetLibraryError("CATALOG_UNREADABLE", f"素材台账不可读：{exc}") from exc
    if not isinstance(data, dict):
        raise AssetLibraryError("CATALOG_CORRUPT", "素材台账顶层结构必须是对象")
    if any(not isinstance(item, dict) for item in data.values()):
        raise AssetLibraryError("CATALOG_CORRUPT", "素材台账条目必须是对象")
    return data


@contextmanager
def _catalog_file_lock():
    """Serialize Library catalog transactions across threads and processes."""
    lock_path = library_root() / ".catalog.lock"
    # The lock is part of the trusted Library namespace. Never follow a
    # pre-existing symlink/reparse point to an external lock target.
    _ensure_library_path_has_no_redirects(lock_path)
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(os.fspath(lock_path), flags, 0o600)
    except OSError as exc:
        raise AssetLibraryError(
            "CATALOG_LOCK_UNSAFE", f"无法安全打开素材台账锁文件：{exc}"
        ) from exc
    with os.fdopen(descriptor, "a+b") as handle:
        _ensure_library_path_has_no_redirects(lock_path)
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise AssetLibraryError(
                "CATALOG_LOCK_UNSAFE", "素材台账锁文件必须是普通文件"
            )
        if os.name == "nt":
            import msvcrt

            try:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"0")
                    handle.flush()
            except OSError:
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    raise
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.02)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _catalog_lock():
    """Thread + process lock for catalog read/modify/write transactions.

    Re-entering from the same thread (for example a public history transaction
    that owns the catalog lock and calls an inner saver/restorer) must not try
    to take the process file lock a second time on a new descriptor.
    """
    depth = getattr(_CATALOG_LOCK_STATE, "depth", 0)
    if depth:
        _CATALOG_LOCK_STATE.depth = depth + 1
        try:
            yield
        finally:
            _CATALOG_LOCK_STATE.depth = depth
        return
    with _CATALOG_THREAD_LOCK, _catalog_file_lock():
        _CATALOG_LOCK_STATE.depth = 1
        try:
            yield
        finally:
            _CATALOG_LOCK_STATE.depth = 0


def _save_catalog(catalog: dict) -> None:
    """Atomically replace catalog.json; caller owns _catalog_lock()."""
    path = _catalog_path()
    parent = path.parent
    _ensure_library_path_has_no_redirects(parent)
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AssetLibraryError(
            "ASSET_PATH_INVALID", f"素材台账目录无法安全创建：{exc}"
        ) from exc
    _ensure_library_path_has_no_redirects(parent)
    if not parent.is_dir():
        raise AssetLibraryError("ASSET_PATH_INVALID", "素材台账父目录不是可信的普通目录")

    descriptor: Optional[int] = None
    temporary: Optional[Path] = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".catalog-", suffix=".tmp", dir=str(parent)
        )
        temporary = Path(temporary_name)

        # The path may be redirected between the pre-check and mkstemp. Verify
        # both the namespace and the returned descriptor before writing JSON.
        _ensure_library_path_has_no_redirects(parent)
        _ensure_library_path_has_no_redirects(temporary)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise AssetLibraryError(
                "CATALOG_PATH_INVALID",
                "素材台账临时文件描述符必须指向普通文件",
            )

        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            descriptor = None
            handle.write(json.dumps(catalog, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())

        # Keep the catalog leaf and its ancestors trusted immediately before
        # atomic replacement; a catalog entry is not allowed to escape Library.
        _ensure_library_path_has_no_redirects(parent)
        _ensure_library_path_has_no_redirects(path)
        try:
            destination_info = path.lstat()
        except FileNotFoundError:
            destination_info = None
        if destination_info is not None and not stat.S_ISREG(destination_info.st_mode):
            raise AssetLibraryError(
                "CATALOG_UNSAFE", "素材台账目标必须是普通文件"
            )

        if not atomic_replace(temporary, path):
            raise AssetLibraryError(
                "CATALOG_DURABILITY_UNCONFIRMED",
                "素材库台账已原子替换，但目录持久化未确认；请安全重试",
            )
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def content_hash(file_path: str, chunk: int = 1 << 20) -> str:
    """§25 内容 hash（sha256；1MB 块流式读，大视频不爆内存）。"""
    h = hashlib.sha256()
    with _open_asset_source_verified(Path(file_path)) as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()[:24]


def find_by_hash(file_path: str) -> Optional[dict]:
    """内容 hash 查重（§25：同一文件重复上传 = 同一 Asset，复用既有条目）。"""
    try:
        chash = content_hash(file_path)
    except OSError:
        return None
    for a in _load_catalog().values():
        if a.get("content_hash") == chash:
            return a
    return None


def find_by_path(file_path: str) -> Optional[dict]:
    """按文件绝对路径查 Library 条目。

    上传素材入库时 `file` 就是这个绝对路径（文件名 stem 又是 asset_id），
    因此这是「项目里那个文件 → Library 条目」最直接的键。语义（description/
    tags）只登记在 Library，素材清单必须靠它回落，否则上传素材永远是「无描述」。
    """
    if not file_path:
        return None
    try:
        target = os.path.normcase(str(Path(file_path).resolve()))
    except OSError:
        return None
    for a in _load_catalog().values():
        stored = a.get("file") or ""
        if not stored:
            continue
        try:
            if os.path.normcase(str(Path(stored).resolve())) == target:
                return a
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# §26 上传链：安检 → probe → 缩略图 → hash → Metadata → Library
# ---------------------------------------------------------------------------

def _check_magic(path: Path) -> None:
    """magic bytes 校验（扩展名说谎直接拒）。"""
    try:
        with _open_asset_source_verified(path) as handle:
            head = handle.read(16)
    except OSError as exc:
        raise AssetLibraryError("UNREADABLE", f"文件不可读：{exc}")
    if head.startswith(b"\x1a\x45\xdf\xa3") or head.startswith(b"RIFF"):
        return  # mkv/webm/avi/webp 容器
    if head.startswith(b"\xff\xd8\xff"):
        return  # jpeg
    if head.startswith(b"\x89PNG"):
        return  # png
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return  # mp4/mov
    raise AssetLibraryError("BAD_FILE_TYPE", "文件内容与扩展名不符（已拒绝）")


def import_asset(file_path: str, source: str = "user",
                 tags: Optional[List[str]] = None,
                 description: str = "",
                 commercial_status: str = USER_SUPPLIED,
                 license_note: str = "",
                 source_id: str = "", source_page: str = "",
                 creator: str = "") -> dict:
    """§26 上传/登记入口：文件 → Asset Library 条目（项目无关，可复用）。

    source: user | generated | pexels | pixabay | coverr
    commercial_status: §32（user 素材固定 USER_SUPPLIED——不默认写 CLEAR）
    返回 §25 完整 Asset 元数据。
    """
    p = Path(file_path)
    if not p.is_file():
        raise AssetLibraryError("NOT_FOUND", f"素材文件不存在：{file_path}")
    ext = p.suffix.lower()
    if ext in UPLOAD_VIDEO_EXTS:
        kind = "video"
    elif ext in UPLOAD_IMAGE_EXTS:
        kind = "image"
    elif ext in VIDEO_EXTS | IMAGE_EXTS:
        # 老格式（.bmp/.m4v 等存量兼容）按扩展归型，但拒绝新白名单外上传
        kind = "video" if ext in VIDEO_EXTS else "image"
    else:
        raise AssetLibraryError("UNSUPPORTED_EXT", f"不支持的素材类型 {ext}")

    # Track one source-file version across magic validation, dedup, probe and copy.
    try:
        source_version = _asset_file_version(p.stat())
    except OSError as exc:
        raise AssetLibraryError("UNREADABLE", f"源素材不可读：{exc}") from exc

    _check_magic(p)
    _require_asset_source_version(p, source_version)

    # 内容 hash 查重：同一文件 = 同一 Asset（§25）。The digest is
    # bound to the same source identity used by probe and eventual Library copy.
    existing = find_by_hash(str(p))
    chash = content_hash(str(p))
    _require_asset_source_version(p, source_version)
    if existing:
        return _index_asset_import_result(existing)

    # probe（§27 自动检测：尺寸/方向/时长/帧率/含音频/编码）
    meta: dict = {"type": kind}
    from video_director import prober
    if kind == "video":
        probe = prober.probe_media(str(p))
        if not probe.has_video_stream:
            raise AssetLibraryError("NO_VIDEO_STREAM", "文件没有视频流")
        meta.update({"duration": probe.duration, "width": probe.width,
                     "height": probe.height, "fps": probe.fps,
                     "has_audio": bool(probe.has_audio_stream),
                     "codec": probe.codec})  # §27 自动检测编码
    else:
        probe = prober.probe_image(str(p))
        meta.update({"width": probe.width, "height": probe.height})
    _require_asset_source_version(p, source_version)
    orientation = ("portrait" if meta.get("height", 0) > meta.get("width", 0)
                   else "landscape" if meta.get("width", 0) > meta.get("height", 0)
                   else "square")
    meta["orientation"] = orientation

    # Serialize the final dedup/copy/catalog transaction. The earlier hash lookup
    # is only a fast path; this second check closes concurrent import races.
    with _catalog_lock():
        catalog = _load_catalog()
        existing = next(
            (item for item in catalog.values() if item.get("content_hash") == chash),
            None,
        )
        if existing:
            entry = existing
            was_imported = False
        else:
            _ensure_dirs()
            zone = {"user": "local", "generated": "generated",
                    "pexels": "stock", "pixabay": "stock", "coverr": "stock"}.get(source, "local")
            asset_id = f"{zone}-{chash[:12]}-{int(time.time()) % 100000}"
            while asset_id in catalog:
                asset_id = f"{zone}-{chash[:12]}-{uuid.uuid4().hex[:8]}"
            dst_dir = library_root() / zone
            dst = dst_dir / f"{asset_id}{ext}"
            stored_file = file_path
            if p.resolve() != dst.resolve():
                _copy_asset_source_verified(
                    p,
                    dst,
                    expected_content_hash=chash,
                    expected_source_version=source_version,
                )
                stored_file = str(dst)

            entry = {
                "asset_id": asset_id, "type": kind, "source": source,
                "source_id": source_id, "source_page": source_page, "creator": creator,
                "file": stored_file, "width": meta.get("width"),
                "height": meta.get("height"), "duration": meta.get("duration"),
                "fps": meta.get("fps"), "has_audio": meta.get("has_audio"),
                "codec": meta.get("codec"),
                "orientation": orientation,
                "tags": tags or [], "description": description,
                "commercial_status": commercial_status, "license_note": license_note,
                "created_at": time.time(), "content_hash": chash,
            }
            catalog[asset_id] = entry
            try:
                _save_catalog(catalog)
            except OSError:
                if stored_file != str(p) and Path(stored_file).is_file():
                    Path(stored_file).unlink(missing_ok=True)
                raise
            was_imported = True

    if was_imported:
        logger.info(f"asset_library: 入库 {asset_id} ({kind}/{source}, hash={chash[:10]})")
    return _index_asset_import_result(entry)


def register_generated(file_path: str, prompt: str = "",
                       tags: Optional[List[str]] = None) -> dict:
    """§39 生成产物入 Asset Registry（AI 图片/视频 = 普通 Asset，无差别）。"""
    return import_asset(file_path, source="generated", tags=tags,
                        description=prompt,
                        commercial_status=CLEAR,
                        license_note="AI generated in-app")


def register_stock(file_path: str, provider: str, source_id: str = "",
                   source_page: str = "", creator: str = "",
                   license_note: str = "") -> dict:
    """§31 Stock 素材登记（provider/creator/attribution 可追溯）。"""
    policy = {"pexels": (CLEAR, "Pexels License（需归属）"),
              "pixabay": (CLEAR, "Pixabay Content License"),
              "coverr": (CLEAR, "Coverr License（需 attribution）")}
    status, note = policy.get(provider, (UNKNOWN, license_note or ""))
    return import_asset(file_path, source=provider, source_id=source_id,
                        source_page=source_page, creator=creator,
                        commercial_status=status, license_note=note or license_note)


def _publish_thumbnail(temporary: Path, destination: Path) -> None:
    """Publish a completed thumbnail only inside the validated Library namespace."""
    parent = destination.parent
    _ensure_library_path_has_no_redirects(parent)
    _ensure_library_path_has_no_redirects(temporary)
    try:
        temporary_info = temporary.lstat()
    except OSError as exc:
        raise AssetLibraryError(
            "THUMBNAIL_PATH_INVALID", f"无法检查缩略图临时文件：{exc}"
        ) from exc
    if not stat.S_ISREG(temporary_info.st_mode) or temporary_info.st_size <= 0:
        raise AssetLibraryError(
            "THUMBNAIL_PATH_INVALID", "缩略图临时产物必须是非空普通文件"
        )

    _ensure_library_path_has_no_redirects(destination)
    try:
        destination_info = destination.lstat()
    except FileNotFoundError:
        destination_info = None
    except OSError as exc:
        raise AssetLibraryError(
            "THUMBNAIL_PATH_INVALID", f"无法检查缩略图目标：{exc}"
        ) from exc
    if destination_info is not None and not stat.S_ISREG(destination_info.st_mode):
        raise AssetLibraryError(
            "THUMBNAIL_PATH_INVALID", "缩略图目标必须是普通文件"
        )

    os.replace(temporary, destination)


def make_thumbnail(asset_id: str, src_file: Optional[str] = None,
                   media_type: Optional[str] = None) -> Optional[str]:
    """Generate a thumbnail through FFmpeg stdout, then atomically publish it.

    FFmpeg never opens a cache path. Its JPEG bytes are captured through stdout;
    only after the process exits and the Library namespace is revalidated do we
    create a private temp file and write those bytes through its open descriptor.
    """
    entry = get_asset(asset_id)
    if not entry and not src_file:
        return None
    try:
        thumb = _validated_thumbnail_path(asset_id)
        _ensure_library_path_has_no_redirects(thumb)
        try:
            existing = thumb.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISREG(existing.st_mode):
                raise AssetLibraryError(
                    "THUMBNAIL_PATH_INVALID", "缩略图目标必须是普通文件"
                )
            return str(thumb)
    except AssetLibraryError as exc:
        logger.warning(f"asset_library: 缩略图路径被拒绝 {asset_id}: {exc}")
        return None

    src = src_file or str((entry or {}).get("file") or "")
    kind = media_type or (entry or {}).get("type")
    if not src or not os.path.isfile(src):
        return None

    temporary: Optional[Path] = None
    descriptor: Optional[int] = None
    try:
        thumb_dir = thumb.parent
        _ensure_library_path_has_no_redirects(thumb_dir)
        from video_director import prober as _prober
        ff = _prober._resolve_ffmpeg()
        if not ff:
            logger.warning(f"asset_library: 缩略图失败 {asset_id}: 找不到 ffmpeg 可执行文件")
            return None

        def extract(*, seek_one_second: bool):
            command = [ff, "-y", "-loglevel", "error"]
            if seek_one_second:
                command += ["-ss", "1.0"]
            command += ["-i", src, "-vf", "scale=320:-2", "-vframes", "1",
                        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
            return subprocess.run(
                command, capture_output=True, text=False, timeout=60
            )

        # 视频优先取 1s 帧；短视频仍回退首帧。 Neither attempt is allowed
        # to open or write any file under the thumbnail namespace.
        proc = extract(seek_one_second=(kind == "video"))
        output = proc.stdout if proc.returncode == 0 else b""
        if not output and kind == "video":
            fallback = extract(seek_one_second=False)
            output = fallback.stdout if fallback.returncode == 0 else b""
            if not output:
                detail = fallback.stderr.decode("utf-8", "replace")[:200]
                logger.warning(f"asset_library: 缩略图失败 {asset_id}: {detail}")
                return None
        elif not output:
            detail = proc.stderr.decode("utf-8", "replace")[:200]
            logger.warning(f"asset_library: 缩略图失败 {asset_id}: {detail}")
            return None

        # Revalidate after FFmpeg exits. Only now create a temp entry, and
        # write through the already-open descriptor rather than a path reopened
        # by a child process.
        _ensure_library_path_has_no_redirects(thumb_dir)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{asset_id}.", suffix=".tmp.jpg", dir=str(thumb_dir)
        )
        temporary = Path(temporary_name)
        _ensure_library_path_has_no_redirects(thumb_dir)
        _ensure_library_path_has_no_redirects(temporary)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise AssetLibraryError(
                "THUMBNAIL_PATH_INVALID", "缩略图临时文件描述符必须是普通文件"
            )
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(output)
            stream.flush()
            os.fsync(stream.fileno())

        _publish_thumbnail(temporary, thumb)
        return str(thumb)
    except Exception as exc:  # noqa: BLE001 缩略图失败不阻断入库
        logger.warning(f"asset_library: 缩略图失败 {asset_id}: {exc}")
        return None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def get_asset(asset_id: str) -> Optional[dict]:
    return _load_catalog().get(asset_id)


def _save_asset_shot_index_state(
    asset_id: str, expected_content_hash: str, state: dict,
) -> None:
    """Persist compact shot-index status; keyframe files stay in the sidecar cache."""
    with _catalog_lock():
        catalog = _load_catalog()
        entry = catalog.get(asset_id)
        if entry is None or entry.get("content_hash") != expected_content_hash:
            raise AssetLibraryError(
                "ASSET_CHANGED_DURING_SHOT_INDEX",
                "镜头索引期间素材记录已变化，拒绝写入过期索引状态",
            )
        entry["shot_index"] = state
        catalog[asset_id] = entry
        try:
            _save_catalog(catalog)
        except OSError as exc:
            raise AssetLibraryError(
                "SHOT_INDEX_STATUS_SAVE_FAILED",
                f"镜头索引状态写入失败：{exc}",
            ) from exc



def load_asset_shot_index(asset_id: str):
    """Load a Library video's persisted shot index without opening the source file.

    This read-only path uses the asset's stored SHA-256/cache-key pair. It is
    intentionally separate from build_asset_shot_index(), which re-hashes the
    current source before building or reusing an index.
    """
    from video_director import shot_index

    aid = str(asset_id or "").strip()
    if not aid:
        raise AssetLibraryError("ASSET_NOT_FOUND", "素材 ID 不能为空")

    with _catalog_lock():
        entry = _load_catalog().get(aid)
        if entry is None:
            raise AssetLibraryError("ASSET_NOT_FOUND", f"素材不存在：{aid}")
        if entry.get("type") != "video":
            raise AssetLibraryError("ASSET_NOT_VIDEO", "镜头索引只适用于视频素材")

        state = entry.get("shot_index")
        if not isinstance(state, dict) or state.get("status") != "READY":
            return None

        content_hash = str(entry.get("content_hash") or "")
        asset_sha256 = str(state.get("asset_sha256") or "")
        cache_key = str(state.get("cache_key") or "")
        if (
            len(content_hash) != 24
            or re.fullmatch(r"[0-9a-f]{64}", asset_sha256) is None
            or asset_sha256[:24] != content_hash
            or re.fullmatch(r"[0-9a-f]{64}", cache_key) is None
            or type(state.get("schema_version")) is not int
            or state.get("schema_version") != shot_index.CACHE_SCHEMA_VERSION
            or state.get("algorithm_version") != shot_index.ALGORITHM_VERSION
        ):
            return None

        cache_root = library_root()
        _ensure_library_subdir(cache_root, "shot-index")

    try:
        return shot_index.load_shot_index(
            cache_root,
            asset_sha256=asset_sha256,
            cache_key=cache_key,
        )
    except shot_index.ShotIndexError as exc:
        if exc.code == "CACHE_PATH_UNSAFE":
            raise AssetLibraryError(exc.code, str(exc)) from exc
        raise AssetLibraryError("SHOT_INDEX_LOAD_FAILED", str(exc)) from exc

def build_asset_shot_index(
    asset_id: str,
    *,
    scene_threshold: float = 0.35,
    min_shot_duration: float = 0.5,
    keyframe_width: int = 640,
):
    """Build/read the local FFmpeg shot index for one Library video asset.

    Cache files live under assets/shot-index. The cache key includes source bytes,
    FFmpeg/algorithm versions, cut parameters, and the midpoint keyframe policy.
    No cloud provider, paid API, or embedding model is involved.
    """
    with _catalog_lock():
        catalog = _load_catalog()
        entry = catalog.get(asset_id)
        if entry is None:
            raise AssetLibraryError("ASSET_NOT_FOUND", f"素材不存在：{asset_id}")
        if entry.get("type") != "video":
            raise AssetLibraryError("ASSET_NOT_VIDEO", "镜头索引只适用于视频素材")
        source_path = _validated_asset_payload_path(asset_id, entry)
        expected_content_hash = str(entry.get("content_hash") or "")
        cache_root = library_root()
        _ensure_library_subdir(cache_root, "shot-index")

    if len(expected_content_hash) != 24:
        raise AssetLibraryError(
            "ASSET_HASH_MISSING", "素材内容指纹缺失，拒绝生成镜头索引",
        )

    from video_director import shot_index

    try:
        result = shot_index.build_shot_index(
            source_path,
            cache_root,
            scene_threshold=scene_threshold,
            min_shot_duration=min_shot_duration,
            keyframe_width=keyframe_width,
        )
    except shot_index.ShotIndexError as exc:
        state = {
            "status": "MISSING",
            "error_code": exc.code,
            "error": str(exc)[:240],
        }
        _save_asset_shot_index_state(asset_id, expected_content_hash, state)
        raise AssetLibraryError("SHOT_INDEX_MISSING", str(exc)) from exc
    except OSError as exc:
        state = {
            "status": "MISSING",
            "error_code": "SHOT_INDEX_STORAGE_ERROR",
            "error": str(exc)[:240],
        }
        _save_asset_shot_index_state(asset_id, expected_content_hash, state)
        raise AssetLibraryError("SHOT_INDEX_MISSING", str(exc)) from exc

    if result.asset_sha256[:24] != expected_content_hash:
        state = {
            "status": "MISSING",
            "error_code": "ASSET_CHANGED_DURING_SHOT_INDEX",
            "error": "索引期间素材内容指纹发生变化",
        }
        _save_asset_shot_index_state(asset_id, expected_content_hash, state)
        raise AssetLibraryError(
            "ASSET_CHANGED_DURING_SHOT_INDEX",
            "索引期间素材内容指纹发生变化，拒绝发布索引",
        )

    summary = {
        "status": "READY",
        "schema_version": shot_index.CACHE_SCHEMA_VERSION,
        "algorithm_version": shot_index.ALGORITHM_VERSION,
        "cache_key": result.cache_key,
        "asset_sha256": result.asset_sha256,
        "duration": result.duration,
        "shot_count": len(result.shots),
    }
    _save_asset_shot_index_state(asset_id, expected_content_hash, summary)
    return result


def _index_asset_import_result(entry: dict) -> dict:
    """Index imported video locally without making optional FFmpeg failure fatal."""
    if not isinstance(entry, dict) or entry.get("type") != "video":
        return entry
    asset_id = str(entry.get("asset_id") or "")
    try:
        build_asset_shot_index(asset_id)
    except AssetLibraryError as exc:
        logger.warning(f"asset_library: 镜头索引未就绪 {asset_id}: {exc}")
        current = get_asset(asset_id)
        fallback = dict(current if current is not None else entry)
        current_state = fallback.get("shot_index")
        if isinstance(current_state, dict) and current_state.get("status") == "MISSING":
            return fallback
        # If catalog persistence itself failed, the durable record cannot carry
        # MISSING; still make the returned import result honest about the failure.
        fallback["shot_index"] = {
            "status": "MISSING",
            "error_code": exc.code,
            "error": str(exc)[:240],
            "status_persisted": False,
        }
        return fallback
    return get_asset(asset_id) or entry


def update_asset_semantics(asset_id: str, description: Optional[str] = None,
                           tags: Optional[List[str]] = None) -> dict:
    """写入素材语义（§25 description/tags）。

    只改语义字段：file / source / 权利 / content_hash 一律不动——语义是人对
    画面的判断，不能顺手把溯源信息一起覆盖掉。None 表示「该字段不修改」；
    传空字符串或空列表表示显式清空。写入后素材清单与 LLM 匹配立即可用。
    """
    with _catalog_lock():
        catalog = _load_catalog()
        entry = catalog.get(asset_id)
        if entry is None:
            raise AssetLibraryError("ASSET_NOT_FOUND", f"素材不存在：{asset_id}")
        if description is not None:
            entry["description"] = str(description).strip()
        if tags is not None:
            entry["tags"] = [str(t).strip() for t in tags if str(t).strip()]
        entry["semantics_updated_at"] = time.time()
        catalog[asset_id] = entry
        _save_catalog(catalog)
    logger.info(f"asset_library: 语义更新 {asset_id}")
    return entry


def list_assets(kind: Optional[str] = None, source: Optional[str] = None,
                q: str = "", only_clear: bool = False) -> List[dict]:
    """Library 列表（§26 全局素材；项目无关）。"""
    out = []
    for a in sorted(_load_catalog().values(), key=lambda x: -x.get("created_at", 0)):
        if kind and a.get("type") != kind:
            continue
        if source and a.get("source") != source:
            continue
        if only_clear and a.get("commercial_status") not in (CLEAR, USER_SUPPLIED):
            continue
        if q:
            hay = " ".join([a.get("asset_id", ""), " ".join(a.get("tags", [])),
                            a.get("description", "")]).lower()
            if q.lower() not in hay:
                continue
        out.append(a)
    return out


_ASSET_USAGE_ZONES = ("local", "generated", "stock")


def _usage_storage_root() -> Path:
    """Resolve the storage root without creating it when possible."""
    try:
        return config.composer_storage_root(create=False)
    except TypeError:
        return config.composer_storage_root()


def _usage_unknown(message: str) -> AssetLibraryError:
    return AssetLibraryError("ASSET_USAGE_UNKNOWN", message)


def _usage_is_reparse(path: Path, metadata: os.stat_result) -> bool:
    if stat.S_ISLNK(metadata.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if int(getattr(metadata, "st_file_attributes", 0) or 0) & reparse_flag:
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _usage_manifest_rows(project_dir: Path, project_id: str) -> list[dict]:
    """Read assets/manifest.json without creating locks or project files."""
    assets = project_dir / "assets"
    try:
        assets_info = assets.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise _usage_unknown(f"项目 {project_id} 的 assets 目录无法核验：{exc}") from exc
    if _usage_is_reparse(assets, assets_info) or not stat.S_ISDIR(assets_info.st_mode):
        raise _usage_unknown(f"项目 {project_id} 的 assets 目录不是可信普通目录")
    manifest = assets / "manifest.json"
    try:
        info = manifest.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise _usage_unknown(f"项目 {project_id} 的素材清单无法核验：{exc}") from exc
    if _usage_is_reparse(manifest, info) or not stat.S_ISREG(info.st_mode):
        raise _usage_unknown(f"项目 {project_id} 的素材清单不是可信普通文件")
    try:
        raw = manifest.read_bytes()
        rows = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _usage_unknown(f"项目 {project_id} 的素材清单损坏或不可读：{exc}") from exc
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        raise _usage_unknown(f"项目 {project_id} 的素材清单结构无效")
    return rows


def _asset_id_from_library_reference(
    raw: object, project_root: Path, storage_root: Path,
) -> str | None:
    """Extract an Asset Library id from a path pointing at assets/<zone>/<id>.*."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().split("#", 1)[0].strip()
    if not value:
        return None
    value = unquote(value)
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) and not re.match(
        r"^[A-Za-z]:[\\/]", value
    ):
        return None
    try:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = Path(os.path.normpath(str(project_root / value)))
        else:
            candidate = Path(os.path.normpath(str(candidate)))
        assets_root = Path(os.path.normpath(str(storage_root / "assets")))
        rel = os.path.relpath(
            os.path.normcase(str(candidate)), os.path.normcase(str(assets_root))
        )
    except (OSError, ValueError, TypeError):
        return None
    if rel in ("", ".") or rel == ".." or rel.startswith(".." + os.sep):
        return None
    parts = rel.split(os.sep)
    if len(parts) != 2 or parts[0] not in _ASSET_USAGE_ZONES:
        return None
    stem = Path(parts[1]).stem
    return stem if _ASSET_ID_RE.fullmatch(stem) else None


def _manifest_rows_asset_ids(
    rows: list[dict], project_root: Path, storage_root: Path,
) -> set[str]:
    ids: set[str] = set()
    for row in rows:
        for key in ("id", "asset_id"):
            value = row.get(key)
            if isinstance(value, str) and value.strip():
                ids.add(value.strip())
        ref_id = _asset_id_from_library_reference(
            row.get("file"), project_root, storage_root
        )
        if ref_id:
            ids.add(ref_id)
    return ids


def _document_asset_ids(
    doc: dict, project_root: Path, storage_root: Path, project_id: str,
) -> set[str]:
    from video_director.film_dependency_closure import _parse_clip_grade

    ids: set[str] = set()
    for track in doc.get("tracks", []) or []:
        if not isinstance(track, dict):
            continue
        for clip in track.get("clips", []) or []:
            if not isinstance(clip, dict):
                continue
            attrs = clip.get("attrs") or {}
            if not isinstance(attrs, dict):
                continue
            asset_id = attrs.get("data-asset-id")
            if isinstance(asset_id, str) and asset_id.strip():
                ids.add(asset_id.strip())
            if "data-film-grade" in attrs:
                grade = _parse_clip_grade(attrs)
                if grade is None or grade.get("invalid"):
                    raise _usage_unknown(
                        f"项目 {project_id} 的 FilmDocument 调色数据损坏，引用状态无法核验"
                    )
                lut_id = grade.get("lut_asset_id")
                if isinstance(lut_id, str) and lut_id.strip():
                    ids.add(lut_id.strip())
            for key in ("src", "poster"):
                ref_id = _asset_id_from_library_reference(
                    attrs.get(key), project_root, storage_root
                )
                if ref_id:
                    ids.add(ref_id)
    return ids


def _film_asset_ids(
    project_dir: Path, project_id: str, storage_root: Path,
) -> set[str]:
    from video_director import film_document as fd

    film_path = project_dir / fd.FILM_NAME
    try:
        info = film_path.lstat()
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise _usage_unknown(f"项目 {project_id} 的 film.html 无法核验：{exc}") from exc
    if _usage_is_reparse(film_path, info) or not stat.S_ISREG(info.st_mode):
        raise _usage_unknown(f"项目 {project_id} 的 film.html 不是可信普通文件")
    try:
        text = film_path.read_bytes().decode("utf-8")
        doc = fd.parse_film(text)
    except (OSError, UnicodeDecodeError, fd.FilmError, ValueError) as exc:
        raise _usage_unknown(f"项目 {project_id} 的 film.html 损坏或不可读：{exc}") from exc
    return _document_asset_ids(doc, project_dir, storage_root, project_id)


def _history_asset_ids(
    project_id: str, project_dir: Path, storage_root: Path,
) -> tuple[set[str], list[dict]]:
    from video_director import film_document as fd
    from video_director import history_read_service as read_service

    metadata_root = project_dir / ".video-director"
    try:
        metadata_info = metadata_root.lstat()
    except FileNotFoundError:
        return set(), []
    except OSError as exc:
        raise _usage_unknown(f"项目 {project_id} 的历史元数据目录无法核验：{exc}") from exc
    if _usage_is_reparse(metadata_root, metadata_info) or not stat.S_ISDIR(
        metadata_info.st_mode
    ):
        raise _usage_unknown(f"项目 {project_id} 的历史元数据目录不是可信普通目录")
    history_root = metadata_root / "history"
    try:
        history_info = history_root.lstat()
    except FileNotFoundError:
        return set(), []
    except OSError as exc:
        raise _usage_unknown(f"项目 {project_id} 的历史目录无法核验：{exc}") from exc
    if _usage_is_reparse(history_root, history_info) or not stat.S_ISDIR(
        history_info.st_mode
    ):
        raise _usage_unknown(f"项目 {project_id} 的历史目录不是可信普通目录")

    try:
        listed = read_service.list_versions(project_id)
    except Exception as exc:
        raise _usage_unknown(f"项目 {project_id} 的历史版本无法核验：{exc}") from exc
    status = listed.get("status") if isinstance(listed, dict) else None
    if status == "UNINITIALIZED":
        return set(), []
    if status != "READY":
        raise _usage_unknown(f"项目 {project_id} 的历史版本状态无法核验")
    ids: set[str] = set()
    version_refs: list[dict] = []
    verified: set[tuple] = set()
    for row in listed.get("versions") or []:
        if not isinstance(row, dict):
            raise _usage_unknown(f"项目 {project_id} 的历史版本记录无效")
        version_id = row.get("version_id")
        try:
            manifest = read_service.read_manifest(project_id, version_id)
            read_service.verify_manifest_objects(
                project_id, manifest, verified=verified
            )
        except Exception as exc:
            raise _usage_unknown(
                f"项目 {project_id} 历史版本 {version_id} 损坏或缺失：{exc}"
            ) from exc
        version_ids: set[str] = set()
        entries = manifest.get("entries") or []
        entry_by_ref: dict[str, dict] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise _usage_unknown(f"项目 {project_id} 历史版本条目无效")
            ref = entry.get("ref")
            if isinstance(ref, str):
                entry_by_ref[ref] = entry
            if entry.get("entry_type") == "asset_id" or (
                isinstance(ref, str) and ref.startswith("asset-id/")
            ):
                asset_id = entry.get("asset_id")
                if (not isinstance(asset_id, str) or not asset_id) and isinstance(ref, str):
                    asset_id = ref[len("asset-id/"):] if ref.startswith("asset-id/") else None
                if not isinstance(asset_id, str) or not _ASSET_ID_RE.fullmatch(asset_id):
                    raise _usage_unknown(f"项目 {project_id} 历史版本素材引用无效")
                version_ids.add(asset_id)
        for ref in (fd.FILM_NAME, "assets/manifest.json"):
            if ref not in entry_by_ref:
                continue
            try:
                data = read_service.read_version_file(project_id, version_id, ref)["data"]
                if ref == fd.FILM_NAME:
                    doc = fd.parse_film(data.decode("utf-8"))
                    version_ids |= _document_asset_ids(
                        doc, project_dir, storage_root, project_id
                    )
                else:
                    rows = json.loads(data.decode("utf-8"))
                    if not isinstance(rows, list) or any(
                        not isinstance(item, dict) for item in rows
                    ):
                        raise ValueError("manifest structure invalid")
                    version_ids |= _manifest_rows_asset_ids(
                        rows, project_dir, storage_root
                    )
            except Exception as exc:
                raise _usage_unknown(
                    f"项目 {project_id} 历史版本 {version_id} 的 {ref} 无法核验：{exc}"
                ) from exc
        if version_ids:
            ids |= version_ids
            version_refs.append({
                "project_id": project_id,
                "version_id": version_id,
            })
    return ids, version_refs


def asset_usage_details(asset_id: str) -> dict:
    """Return project and retained history-version references for one asset.

    The scan is read-only: it never initializes Project History, creates locks
    or modifies project files. Any trusted-state failure is reported as
    ``ASSET_USAGE_UNKNOWN`` rather than being treated as "unused".
    """
    used: list[str] = []
    used_versions: list[dict] = []
    root = _usage_storage_root()
    try:
        root_metadata = root.lstat()
    except FileNotFoundError:
        return {"used_in": used, "used_in_versions": used_versions}
    except OSError as exc:
        raise _usage_unknown(f"无法检查项目素材根目录：{exc}") from exc
    if _usage_is_reparse(root, root_metadata) or not stat.S_ISDIR(root_metadata.st_mode):
        raise _usage_unknown("项目素材根目录不是可信的普通目录，已拒绝删除")
    try:
        projects = list(root.iterdir())
    except OSError as exc:
        raise _usage_unknown(f"无法枚举项目素材清单：{exc}") from exc
    for project_dir_path in projects:
        try:
            project_metadata = project_dir_path.lstat()
        except FileNotFoundError:
            # SQLite WAL/SHM sidecars and other transient storage entries can
            # disappear after root.iterdir() snapshots them. A vanished entry
            # cannot be a live project directory; do not turn normal SQLite
            # cleanup into an indeterminate asset-reference scan.
            continue
        except OSError as exc:
            raise _usage_unknown(
                f"无法检查项目目录 {project_dir_path.name}：{exc}"
            ) from exc
        if _usage_is_reparse(project_dir_path, project_metadata):
            raise _usage_unknown(
                f"项目目录 {project_dir_path.name} 是符号链接，引用状态无法核验"
            )
        if not stat.S_ISDIR(project_metadata.st_mode):
            continue
        project_id = project_dir_path.name
        matched = False
        try:
            rows = _usage_manifest_rows(project_dir_path, project_id)
            if asset_id in _manifest_rows_asset_ids(rows, project_dir_path, root):
                matched = True
            if asset_id in _film_asset_ids(project_dir_path, project_id, root):
                matched = True
            history_ids, history_refs = _history_asset_ids(
                project_id, project_dir_path, root
            )
            if asset_id in history_ids:
                matched = True
                used_versions.extend(history_refs)
        except AssetLibraryError:
            raise
        except Exception as exc:
            raise _usage_unknown(
                f"项目 {project_id} 的素材引用无法核验：{exc}"
            ) from exc
        if matched:
            used.append(project_id)
    unique: dict[tuple[str, str], dict] = {}
    for item in used_versions:
        unique[(item["project_id"], item["version_id"])] = item
    ordered_versions = [
        unique[key] for key in sorted(unique, key=lambda key: (key[0], key[1]))
    ]
    return {
        "used_in": sorted(set(used)),
        "used_in_versions": ordered_versions,
    }


def asset_usage(asset_id: str) -> List[str]:
    """扫描项目 manifest、FilmDocument 与保留历史版本引用。"""
    return asset_usage_details(asset_id)["used_in"]


def delete_asset(asset_id: str, *, require_unused: bool = True) -> dict:
    """删除全局 Library Asset；路径或锁目录不可信时返回拒绝结果。"""
    try:
        return _delete_asset_transaction(asset_id, require_unused=require_unused)
    except AssetLibraryError as exc:
        code = exc.code if exc.code == "ASSET_PATH_INVALID" else "ASSET_USAGE_UNKNOWN"
        return {
            "ok": False,
            "code": code,
            "error": f"素材路径或项目引用无法安全核验，已拒绝删除：{exc}",
        }


def _format_usage_versions(versions: list[dict]) -> str:
    return ", ".join(
        f"{item['project_id']}@{item['version_id']}" for item in versions
    )


def _delete_asset_transaction(asset_id: str, *, require_unused: bool = True) -> dict:
    """Execute a single-asset deletion while holding the catalog lock."""
    with _catalog_lock():
        catalog = _load_catalog()
        entry = catalog.get(asset_id)
        if entry is None:
            return {"ok": False, "code": "NOT_FOUND", "error": f"素材不存在：{asset_id}"}
        try:
            payload_path = _validated_asset_payload_path(asset_id, entry)
            thumbnail_path = _validated_thumbnail_path(asset_id)
            details = (
                asset_usage_details(asset_id)
                if require_unused
                else {"used_in": [], "used_in_versions": []}
            )
            used_in = details["used_in"]
            used_in_versions = details["used_in_versions"]
        except AssetLibraryError as exc:
            code = exc.code if exc.code == "ASSET_PATH_INVALID" else "ASSET_USAGE_UNKNOWN"
            return {
                "ok": False, "code": code,
                "error": f"素材路径或项目引用无法安全核验，已拒绝删除：{exc}",
            }
        if used_in or used_in_versions:
            message = f"素材正在被项目引用：{', '.join(used_in)}"
            if used_in_versions:
                message += f"；历史版本：{_format_usage_versions(used_in_versions)}"
            return {
                "ok": False,
                "code": "ASSET_IN_USE",
                "error": message,
                "used_in": used_in,
                "used_in_versions": used_in_versions,
            }
        catalog.pop(asset_id, None)
        try:
            _save_catalog(catalog)
        except (OSError, AssetLibraryError) as exc:
            return {"ok": False, "code": "CATALOG_WRITE_FAILED", "error": f"素材台账写入失败，原素材保留：{exc}"}
        try:
            payload_path.unlink()
            thumbnail_path.unlink(missing_ok=True)
        except OSError as exc:
            return {"ok": False, "code": "DELETE_FAILED", "error": f"素材台账已移除，但文件清理失败：{exc}"}
        return {"ok": True, "asset_id": asset_id}


def delete_assets(asset_ids: List[str]) -> dict:
    """批量删除素材；锁目录或存储根不可信时整批拒绝。"""
    try:
        return _delete_assets_transaction(asset_ids)
    except AssetLibraryError as exc:
        code = exc.code if exc.code == "ASSET_PATH_INVALID" else "ASSET_USAGE_UNKNOWN"
        return {
            "ok": False,
            "code": code,
            "error": f"无法安全核验素材路径或项目引用，整批删除已拒绝：{exc}",
        }


def _delete_assets_transaction(asset_ids: List[str]) -> dict:
    """Execute an all-or-nothing preflight and deletion while holding the catalog lock."""
    ids = list(dict.fromkeys(str(x).strip() for x in (asset_ids or []) if str(x).strip()))
    if not ids:
        return {"ok": False, "code": "EMPTY_SELECTION", "error": "未选择素材"}
    with _catalog_lock():
        catalog = _load_catalog()
        missing = [x for x in ids if x not in catalog]
        usage = {}
        usage_versions = {}
        payload_paths = {}
        thumbnail_paths = {}
        try:
            for aid in ids:
                if aid in catalog:
                    payload_paths[aid] = _validated_asset_payload_path(aid, catalog[aid])
                    thumbnail_paths[aid] = _validated_thumbnail_path(aid)
                    details = asset_usage_details(aid)
                    if details["used_in"] or details["used_in_versions"]:
                        usage[aid] = details["used_in"]
                        usage_versions[aid] = details["used_in_versions"]
        except AssetLibraryError as exc:
            code = exc.code if exc.code == "ASSET_PATH_INVALID" else "ASSET_USAGE_UNKNOWN"
            return {
                "ok": False, "code": code,
                "error": f"无法安全核验素材路径或项目引用，整批删除已拒绝：{exc}",
            }
        if missing:
            return {"ok": False, "code": "NOT_FOUND", "error": "存在不存在的素材：" + ",".join(missing)}
        if usage:
            detail = "；".join(
                f"{aid} → {','.join(refs)}"
                + (
                    f" 历史版本：{_format_usage_versions(usage_versions.get(aid) or [])}"
                    if usage_versions.get(aid) else ""
                )
                for aid, refs in usage.items()
            )
            all_versions = [
                {"asset_id": aid, **item}
                for aid, items in usage_versions.items()
                for item in items
            ]
            return {
                "ok": False,
                "code": "ASSET_IN_USE",
                "error": "所选素材仍被项目引用：" + detail,
                "used_in": usage,
                "used_in_versions": all_versions,
            }

        # Commit the catalog removal atomically before unlinking payloads. If a
        # file unlink fails, the remaining file is an orphan (recoverable), not
        # a catalog row pointing at a missing asset.
        entries = [catalog[aid] for aid in ids]
        for aid in ids:
            catalog.pop(aid, None)
        try:
            _save_catalog(catalog)
        except (OSError, AssetLibraryError) as exc:
            return {
                "ok": False,
                "code": "CATALOG_WRITE_FAILED",
                "error": f"素材台账写入失败，原素材保留：{exc}",
            }

        deleted = []
        for aid, entry in zip(ids, entries):
            try:
                payload_paths[aid].unlink()
                thumbnail_paths[aid].unlink(missing_ok=True)
            except OSError as exc:
                return {
                    "ok": False, "code": "DELETE_FAILED",
                    "error": f"素材台账已移除，但文件清理失败：{exc}",
                    "deleted": deleted, "orphaned": ids[len(deleted):],
                }
            deleted.append(aid)
        return {"ok": True, "deleted": deleted}


def project_reference(project_id: str, asset_id: str) -> bool:
    """§26 项目只保存 Asset Reference：把 Library 资产引用写进项目 manifest。

    （复用项目现有 assets/manifest.json 结构——Layer.asset_id 照旧指向；
    Library 是可复用的源，项目 manifest 是本项目用了哪些。）
    """
    with _catalog_lock():
        entry = _load_catalog().get(asset_id)
        if entry is None:
            raise AssetLibraryError("NOT_FOUND", f"Library 里没有 {asset_id}")
        ref = {
            "id": asset_id, "type": entry["type"], "file": entry["file"],
            "duration": entry.get("duration"), "width": entry.get("width"),
            "height": entry.get("height"), "fps": entry.get("fps"),
            "source": entry.get("source"), "license_note": entry.get("license_note", ""),
            "description": entry.get("description", ""),
            "content_hash": entry.get("content_hash", ""),
        }
        from video_director import project_manifest
        return bool(project_manifest.merge_project_manifest_entries(
            project_id, [ref], _catalog_lock_held=True
        ))


# ---------------------------------------------------------------------------
# §十/§23 ratio 修复：搜索方向由当前项目画幅决定（不硬编码 9:16）
# ---------------------------------------------------------------------------

def project_ratio(project_id: str) -> str:
    """当前项目画幅 → ratio 形态（§10：currentProject.output.aspect）。

    返回 "9:16"/"16:9"/"1:1"/"3:4" 等（_norm_ratio 可归一的三档 + 宽高原始值）。
    """
    try:
        from video_director.editor import load_composition
        ir = load_composition(project_id)
        w, h = ir.project.width, ir.project.height
    except Exception:
        return ""
    if not w or not h:
        return ""
    r = w / h
    if abs(r - 9 / 16) < 0.1:
        return "9:16"
    if abs(r - 16 / 9) < 0.1:
        return "16:9"
    if abs(r - 1.0) < 0.1:
        return "1:1"
    if abs(r - 3 / 4) < 0.1:
        return "3:4"
    return f"{w}x{h}"


def stock_search_params(project_id: str) -> dict:
    """§10/§23：搜索参数从 Project Context 推导（方向/长度自动匹配）。"""
    ratio = project_ratio(project_id)
    if not ratio:
        return {"ratio": "", "orientation": "any"}
    try:
        w, h = (int(x) for x in
                (ratio.split("x") if "x" in ratio else
                 (ratio.split(":")[0], ratio.split(":")[1])))
    except (ValueError, IndexError):
        return {"ratio": ratio, "orientation": "any"}
    orientation = ("portrait" if h > w else "landscape" if w > h else "square")
    return {"ratio": ratio, "orientation": orientation}
