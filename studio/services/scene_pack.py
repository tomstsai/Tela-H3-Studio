# -*- coding: utf-8 -*-
"""BUNNY.Pack/1 scene pack build/parse helpers for storyboard shots.

The pack format is an open ZIP protocol (``manifest.json`` + ``assets/``),
so this module stays on the Python standard library only -- the same
portability guarantee as the reference packer shipped with the protocol.
Lora / recipe fields are intentionally never read or written: Tela Studio
does not switch models or LoRAs per segment.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

PACK_FORMAT = "BUNNY.Pack/1"
PACK_EXT = ".bunnypack.zip"
IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".avif"})
AUD_EXTS = frozenset({".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac"})
MODE_CUT = "cut"
MODE_CONTINUE = "continue"
_CUT_ALIASES = frozenset({"cut", "切镜", "hard_cut", "hardcut"})
_CONTINUE_ALIASES = frozenset({"continue", "续接"})
MAX_PICTURES = 9
MAX_AUDIOS = 3
MIN_PACK_SECONDS = 0.5
MAX_PACK_SECONDS = 15.0
MIN_STUDIO_SECONDS = 1.0
MAX_STUDIO_SECONDS = 30.0
# 1 GB budget for both directions. The importer (MAX_ZIP_BYTES) and the
# exporter (MAX_TOTAL_ASSET_BYTES) must stay in sync or a pack that was just
# imported could not be re-exported (real-world case: an 181 MB pack failed
# to re-export under the old 150 MB export cap). Large exports are served as
# streamed file downloads, so the 1 GB zip never travels as base64 JSON.
MAX_ZIP_BYTES = 1024 * 1024 * 1024
MAX_ASSET_BYTES = 60 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_PROMPT_FILE_BYTES = 256 * 1024
MAX_ZIP_ENTRIES = 512
# Round-trip parity: the exporter must allow at least as much as the importer.
MAX_TOTAL_ASSET_BYTES = 1024 * 1024 * 1024

_HASH_PREFIX_RE = re.compile(r"^[0-9a-f]{12}_")
_BAD_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


class ScenePackError(ValueError):
    """Raised when a scene pack fails validation; routes map it to HTTP 400."""


def _safe_asset_stem(name: str) -> str:
    stem = Path(str(name or "")).stem
    cleaned = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", stem).strip("._")[:60]
    return cleaned or "asset"


def strip_asset_hash_prefix(arc_name: str) -> str:
    """Return the original file name of a deduplicated pack asset member."""
    base = PurePosixPath(str(arc_name or "")).name
    return _HASH_PREFIX_RE.sub("", base) or base


def pack_file_name(title: str) -> str:
    """Build a safe download file name for a scene pack archive."""
    cleaned = _BAD_FILENAME_RE.sub("_", str(title or "").strip()).strip(" ._")[:60]
    return f"{cleaned or 'scene-pack'}{PACK_EXT}"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _is_within(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_member_name(raw: Any) -> str:
    """Normalize one zip member name, rejecting anything that could escape the pack."""
    name = str(raw or "").replace("\\", "/")
    if not name or name.startswith("/"):
        raise ScenePackError("场景包包含非法文件路径")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or any(":" in p for p in parts):
        raise ScenePackError("场景包包含非法文件路径")
    return "/".join(parts)


def _shot_ref_list(sh: dict[str, Any]) -> list[str]:
    raw = sh.get("ref")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x or "").strip()]


def _build_scene_pack(title: str, shots: Any, output_dir: Any, zf: zipfile.ZipFile) -> dict[str, Any]:
    """Build pack members into an open ``zf``; returns meta without zip bytes."""
    root = Path(output_dir).resolve() if output_dir else Path.cwd()
    shot_list = shots if isinstance(shots, list) else []
    segments: list[dict[str, Any]] = []
    warnings: list[str] = []
    pool: dict[str, tuple[str, bytes]] = {}
    total_bytes = 0

    for idx, sh in enumerate(shot_list):
        if not isinstance(sh, dict):
            continue
        shot_no = idx + 1
        prompt = str(sh.get("prompt") or "").strip()
        refs = _shot_ref_list(sh)
        if not prompt and not refs:
            warnings.append(f"第 {shot_no} 镜提示词为空且无参考图，已跳过")
            continue
        try:
            seconds = float(sh.get("seconds"))
        except (TypeError, ValueError):
            seconds = 5.0
        pack_seconds = _clamp(seconds, MIN_PACK_SECONDS, MAX_PACK_SECONDS)
        if abs(pack_seconds - seconds) > 1e-6:
            warnings.append(f"第 {shot_no} 镜时长超出场景包范围，已截断")
        # First exported segment is always a hard cut; later ones follow the
        # Studio "chain from previous shot" checkbox.
        mode = MODE_CUT if not segments else (MODE_CONTINUE if sh.get("chain") is not False else MODE_CUT)
        if len(refs) > MAX_PICTURES:
            warnings.append(f"第 {shot_no} 镜参考图超过 {MAX_PICTURES} 张，已截断")
            refs = refs[:MAX_PICTURES]
        pictures: list[str] = []
        for ref in refs:
            p = Path(str(ref))
            if not p.is_absolute():
                p = root / p
            resolved = p.resolve()
            if not _is_within(resolved, root):
                warnings.append(f"第 {shot_no} 镜参考文件不在输出目录内，已跳过")
                continue
            if not resolved.is_file():
                warnings.append(f"第 {shot_no} 镜参考文件缺失，已跳过")
                continue
            ext = resolved.suffix.lower()
            if ext not in IMG_EXTS:
                warnings.append(f"第 {shot_no} 镜参考图格式不支持，已跳过")
                continue
            try:
                if resolved.stat().st_size > MAX_ASSET_BYTES:
                    warnings.append(f"第 {shot_no} 镜参考文件过大，已跳过")
                    continue
                data = resolved.read_bytes()
            except OSError:
                warnings.append(f"第 {shot_no} 镜参考文件读取失败，已跳过")
                continue
            if not data:
                warnings.append(f"第 {shot_no} 镜参考文件为空，已跳过")
                continue
            sha = hashlib.sha256(data).hexdigest()
            if sha not in pool:
                if total_bytes + len(data) > MAX_TOTAL_ASSET_BYTES:
                    raise ScenePackError("场景包资产总量超出上限")
                arc = f"assets/{sha[:12]}_{_safe_asset_stem(resolved.name)}{ext}"
                pool[sha] = (arc, data)
                total_bytes += len(data)
            pictures.append(pool[sha][0])
        segments.append({
            "id": f"seg_{len(segments) + 1}",
            "title": f"第 {len(segments) + 1} 镜"[:48],
            "duration": round(pack_seconds, 2),
            "mode": mode,
            "prompt": prompt,
            "pictures": pictures,
            "audios": [],
        })

    if not segments:
        raise ScenePackError("没有可导出的分镜内容")

    title_clean = str(title or "").strip()[:80] or "未命名场景包"
    manifest = {"format": PACK_FORMAT, "title": title_clean, "segments": segments}
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    zf.writestr("manifest.json", manifest_bytes)
    for arc, data in pool.values():
        zf.writestr(arc, data)
    return {
        "filename": pack_file_name(title_clean),
        "segment_count": len(segments),
        "asset_count": len(pool),
        "warnings": warnings,
    }


def build_scene_pack_zip(title: str, shots: Any, output_dir: Any) -> dict[str, Any]:
    """Build a BUNNY.Pack/1 archive from Studio storyboard shots.

    ``shots`` are Studio shot dicts (``prompt`` / ``seconds`` / ``chain`` /
    ``ref`` with absolute media paths). Returns ``{ok, zip_base64, filename,
    segment_count, asset_count, warnings}``. Asset bytes are deduplicated by
    SHA-256 and must live under ``output_dir``; anything else is skipped
    with a warning instead of aborting the export.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        meta = _build_scene_pack(title, shots, output_dir, zf)
    meta["ok"] = True
    meta["zip_base64"] = base64.b64encode(buf.getvalue()).decode("ascii")
    return meta


def build_scene_pack_to_file(dest_path: Any, title: str, shots: Any, output_dir: Any) -> dict[str, Any]:
    """Write the pack straight to ``dest_path`` (no base64) for large exports.

    Same semantics as :func:`build_scene_pack_zip` minus ``zip_base64``; on
    any failure the partially written file is removed so a truncated archive
    is never served. Needed because multi-hundred-MB packs cannot travel as
    base64 JSON (the browser string limit would cap exports around 380 MB).
    """
    dest = Path(dest_path)
    try:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            meta = _build_scene_pack(title, shots, output_dir, zf)
    except Exception:
        try:
            dest.unlink()
        except OSError:
            pass
        raise
    meta["ok"] = True
    return meta


def _collect_pack_assets(
    zf: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    raw_list: list[Any],
    allowed_exts: frozenset[str],
    assets: dict[str, bytes],
    warnings: list[str],
    msgs: dict[str, str],
) -> tuple[list[str], int]:
    """Read declared asset members into ``assets``; unsupported entries become warnings."""
    kept: list[str] = []
    dropped = 0
    for item in raw_list:
        try:
            norm = _safe_member_name(item)
        except ScenePackError:
            warnings.append(msgs["path"])
            dropped += 1
            continue
        ext = PurePosixPath(norm).suffix.lower()
        if ext not in allowed_exts:
            warnings.append(msgs["ext"])
            dropped += 1
            continue
        info = members.get(norm)
        if info is None:
            warnings.append(msgs["missing"])
            dropped += 1
            continue
        if info.file_size > MAX_ASSET_BYTES:
            warnings.append(msgs["large"])
            dropped += 1
            continue
        with zf.open(info) as fh:
            blob = fh.read(MAX_ASSET_BYTES + 1)
        if len(blob) > MAX_ASSET_BYTES:
            warnings.append(msgs["large"])
            dropped += 1
            continue
        if norm not in assets:
            assets[norm] = blob
        kept.append(norm)
    return kept, dropped


def parse_scene_pack_zip(content: Any) -> dict[str, Any]:
    """Validate a BUNNY.Pack/1 archive and normalize it for Studio shots.

    Returns ``{ok, title, segments, assets, warnings}``. Segment ``duration``
    is clamped into the Studio 1-30s range, ``mode`` aliases are folded into
    ``cut``/``continue``, and ``assets`` maps archive member names to raw
    bytes so routes can copy them into the uploads folder. Lora/recipe keys
    are ignored on purpose.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise ScenePackError("场景包内容无效")
    data = bytes(content)
    if not data:
        raise ScenePackError("场景包文件为空")
    if len(data) > MAX_ZIP_BYTES:
        raise ScenePackError("场景包文件过大")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        raise ScenePackError("不是有效的 ZIP 场景包文件") from exc

    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ScenePackError("场景包条目数量超出上限")
        members: dict[str, zipfile.ZipInfo] = {}
        total_uncompressed = 0
        for info in infos:
            name = _safe_member_name(info.filename)
            if name in members:
                continue
            members[name] = info
            total_uncompressed += max(0, int(info.file_size))
            if total_uncompressed > MAX_ZIP_BYTES:
                raise ScenePackError("场景包解压后体积超出上限")

        if "manifest.json" not in members:
            raise ScenePackError("场景包缺少 manifest.json")
        manifest_info = members["manifest.json"]
        if manifest_info.file_size > MAX_MANIFEST_BYTES:
            raise ScenePackError("manifest.json 体积超出上限")
        with zf.open(manifest_info) as fh:
            raw_manifest = fh.read(MAX_MANIFEST_BYTES + 1)
        if len(raw_manifest) > MAX_MANIFEST_BYTES:
            raise ScenePackError("manifest.json 体积超出上限")
        try:
            manifest = json.loads(raw_manifest.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ScenePackError("manifest.json 解析失败") from exc
        if not isinstance(manifest, dict):
            raise ScenePackError("manifest.json 解析失败")
        if str(manifest.get("format") or "").strip() != PACK_FORMAT:
            raise ScenePackError(f"场景包格式不匹配，需要 {PACK_FORMAT}")
        title = str(manifest.get("title") or "").strip()[:80]
        raw_segments = manifest.get("segments")
        if not isinstance(raw_segments, list):
            for alias in ("shots", "parts"):
                candidate = manifest.get(alias)
                if isinstance(candidate, list):
                    raw_segments = candidate
                    break
        if not isinstance(raw_segments, list) or not raw_segments:
            raise ScenePackError("场景包缺少非空 segments 数组")

        warnings: list[str] = []
        assets: dict[str, bytes] = {}
        segments: list[dict[str, Any]] = []

        for idx, seg_raw in enumerate(raw_segments):
            seg_no = idx + 1
            if not isinstance(seg_raw, dict):
                raise ScenePackError(f"第 {seg_no} 段定义必须是对象")
            prompt = str(seg_raw.get("prompt") or "").strip()
            prompt_file = str(seg_raw.get("prompt_file") or "").strip()
            if not prompt and prompt_file:
                try:
                    pf_name = _safe_member_name(prompt_file)
                except ScenePackError:
                    pf_name = ""
                if pf_name and pf_name in members:
                    pf_info = members[pf_name]
                    if pf_info.file_size > MAX_PROMPT_FILE_BYTES:
                        warnings.append(f"第 {seg_no} 段 prompt_file 过大，已忽略")
                    else:
                        with zf.open(pf_info) as fh:
                            pf_blob = fh.read(MAX_PROMPT_FILE_BYTES + 1)
                        if len(pf_blob) > MAX_PROMPT_FILE_BYTES:
                            warnings.append(f"第 {seg_no} 段 prompt_file 过大，已忽略")
                        else:
                            prompt = pf_blob.decode("utf-8-sig", errors="replace").strip()
                elif pf_name:
                    warnings.append(f"第 {seg_no} 段 prompt_file 缺失，已忽略")
            if not prompt:
                warnings.append(f"第 {seg_no} 段提示词为空")

            try:
                seconds = float(seg_raw.get("duration", seg_raw.get("seconds", seg_raw.get("sec", 5.0))))
            except (TypeError, ValueError):
                seconds = 5.0
                warnings.append(f"第 {seg_no} 段时长无效，已回退默认")
            pack_seconds = _clamp(seconds, MIN_PACK_SECONDS, MAX_PACK_SECONDS)
            studio_seconds = _clamp(pack_seconds, MIN_STUDIO_SECONDS, MAX_STUDIO_SECONDS)
            if abs(studio_seconds - seconds) > 1e-6:
                warnings.append(f"第 {seg_no} 段时长已截断")

            first = not segments
            mode_raw = str(seg_raw.get("mode") or "").strip().lower()
            if first or mode_raw in _CUT_ALIASES:
                mode = MODE_CUT
            else:
                mode = MODE_CONTINUE
                if mode_raw and mode_raw not in _CONTINUE_ALIASES:
                    warnings.append(f"第 {seg_no} 段 mode 无法识别，已回退默认")

            pics_raw = seg_raw.get("pictures")
            if not isinstance(pics_raw, list):
                pics_raw = seg_raw.get("images") if isinstance(seg_raw.get("images"), list) else []
            pics_raw = [str(x) for x in pics_raw]
            if len(pics_raw) > MAX_PICTURES:
                raise ScenePackError(f"第 {seg_no} 段参考图超过 {MAX_PICTURES} 张上限")
            auds_raw = seg_raw.get("audios")
            if not isinstance(auds_raw, list):
                auds_raw = seg_raw.get("voices") if isinstance(seg_raw.get("voices"), list) else []
            auds_raw = [str(x) for x in auds_raw]
            if len(auds_raw) > MAX_AUDIOS:
                raise ScenePackError(f"第 {seg_no} 段参考音频超过 {MAX_AUDIOS} 条上限")

            pics, pic_dropped = _collect_pack_assets(
                zf, members, pics_raw, IMG_EXTS, assets, warnings,
                {
                    "path": f"第 {seg_no} 段参考图路径非法，已跳过",
                    "ext": f"第 {seg_no} 段参考图格式不支持，已跳过",
                    "missing": f"第 {seg_no} 段参考图文件缺失，已跳过",
                    "large": f"第 {seg_no} 段参考图文件过大，已跳过",
                },
            )
            auds, aud_dropped = _collect_pack_assets(
                zf, members, auds_raw, AUD_EXTS, assets, warnings,
                {
                    "path": f"第 {seg_no} 段音频路径非法，已跳过",
                    "ext": f"第 {seg_no} 段音频格式不支持，已跳过",
                    "missing": f"第 {seg_no} 段音频文件缺失，已跳过",
                    "large": f"第 {seg_no} 段音频文件过大，已跳过",
                },
            )

            pic_refs = sorted({int(k) for k in re.findall(r"<Picture\s+(\d+)>", prompt, re.I)})
            bad_pic = [k for k in pic_refs if k < 1 or k > len(pics)]
            if bad_pic:
                raise ScenePackError(f"第 {seg_no} 段提示词引用的 <Picture {bad_pic[0]}> 超出参考图数量")
            if pic_dropped and pic_refs:
                raise ScenePackError(f"第 {seg_no} 段参考图有缺失，无法安全对应 <Picture> 编号")
            aud_refs = sorted({int(k) for k in re.findall(r"<Audio\s+(\d+)>", prompt, re.I)})
            bad_aud = [k for k in aud_refs if k < 1 or k > len(auds)]
            if bad_aud:
                raise ScenePackError(f"第 {seg_no} 段提示词引用的 <Audio {bad_aud[0]}> 超出音频数量")
            if aud_dropped and aud_refs:
                raise ScenePackError(f"第 {seg_no} 段音频有缺失，无法安全对应 <Audio> 编号")

            segments.append({
                "id": str(seg_raw.get("id") or f"seg_{seg_no}")[:48],
                "title": str(seg_raw.get("title") or f"第 {seg_no} 段").strip()[:48],
                "duration": round(studio_seconds, 2),
                "mode": mode,
                "chain": mode == MODE_CONTINUE,
                "prompt": prompt,
                "pictures": pics,
                "audios": auds,
            })

    return {"ok": True, "title": title, "segments": segments, "assets": assets, "warnings": warnings}
