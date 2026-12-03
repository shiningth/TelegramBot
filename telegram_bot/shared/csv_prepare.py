"""上传前的 CSV 整理：磁链指纹 + 按番号预检库里已有记录。

momo 只按 `magnet_hash` 字符串判重，而库里这一列有三种风格：数字 thread id、帖子 slug
（1080xin 的 `/resources/<slug>`）、文件哈希（ed2k md4-32 / BT sha1-40）。上游 CSV 里也
常见占位或空哈希，只靠 momo 静默跳过会出现「同一部片子重复入库」。

上传前做两件事：

1. 为每行算一个「番号 + 磁链指纹」，预检时用它跟库里的哈希比对；`magnet_hash` 只在
   空值时补上指纹，**绝不覆盖**已有值 —— 覆盖成 infohash 会撞上
   `(magnet_hash, source_site)` 唯一索引，让同一磁力再也进不了别的板块；
2. 用「番号 + 指纹」向 momo 预检，把库里已经存在的行整行摘掉，并数出来告诉调用方。

预检失败（登录不上、接口报错）不阻断导入：记一条日志，剩下的交给 momo 自己判重。
"""

from __future__ import annotations

import csv
import json
import logging
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from telegram_bot.shared.magnetboard_api import magnet_fingerprint

logger = logging.getLogger(__name__)

# lookup(code, ed2k, source_site) -> 命中返回记录（任意真值），未命中返回 None
Lookup = Callable[..., Any]
LookupKey = tuple[str, str, str]

_LINK = re.compile(r"(?:ed2k://|magnet:\?)[^\s\"',]+", re.I)
_TOKEN = re.compile(r"\S+")


@dataclass
class PrepareResult:
    """整理结果：`path` 是实际要上传的文件（无改动时就是原文件）。"""

    path: Path
    rows: int = 0
    total: int = 0
    normalized: int = 0
    existing: int = 0
    duplicated: int = 0
    invalid: int = 0
    checked: bool = False
    skipped_reason: str = ""
    existing_codes: list[str] = field(default_factory=list)

    @property
    def already_known(self) -> int:
        return self.existing + self.duplicated

    def summary(self) -> str:
        parts = [f"rows={self.rows}/{self.total}", f"normalized={self.normalized}"]
        if self.checked:
            parts.append(f"existing={self.existing}")
        if self.checked or self.duplicated:
            parts.append(f"in_file_dupes={self.duplicated}")
        if self.skipped_reason:
            parts.append(f"precheck={self.skipped_reason}")
        return " ".join(parts)


def first_link(value: Any) -> str:
    """从 `magnets` 单元格里取第一条磁链：支持 JSON 数组、纯文本、换行分隔。"""
    if isinstance(value, (list, tuple)):
        for item in value:
            link = first_link(item)
            if link:
                return link
        return ""
    text = str(value or "").strip()
    if not text:
        return ""
    stripped = text.lstrip()
    if stripped[:1] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            items = data if isinstance(data, list) else data.get("magnets") or [data]
            for item in items if isinstance(items, list) else [items]:
                if isinstance(item, str) and item.strip():
                    return item.strip()
                if isinstance(item, dict):
                    for key in ("url", "link", "magnet", "hash"):
                        if item.get(key):
                            return str(item[key]).strip()
            return ""
    match = _LINK.search(text)
    if match:
        return match.group(0)
    token = _TOKEN.search(text)
    return token.group(0) if token else ""


def _open_text(path: Path) -> Any:
    """按 UTF-8（含 BOM）读取；失败再退回 GB18030（国内导出常见）。"""
    try:
        return path.open("r", encoding="utf-8-sig", newline="")
    except UnicodeDecodeError:
        return path.open("r", encoding="gb18030", newline="")


def _lookup_key(row: dict[str, Any], fingerprint: str, default_site: str) -> LookupKey:
    code = str(row.get("code") or "").strip().upper()
    site = str(row.get("source_site") or "").strip() or default_site
    return code, fingerprint, site


def prepare_csv(
    path: Path,
    *,
    lookup: Lookup | None = None,
    prime_sites: Callable[[list[str]], set[str]] | None = None,
    source_site: str = "",
    tmp_dir: Path | None = None,
    workers: int = 8,
    progress: Callable[[int, int], None] | None = None,
) -> PrepareResult:
    """整理 `path` 指向的 CSV，返回要上传的文件与统计；不会修改原文件。

    第一遍扫描统计需要补哈希、去重或预检的行。只有内容需要修改时才重读并写新文件。
    """
    path = Path(path)
    result = PrepareResult(path=path)
    try:
        handle = _open_text(path)
    except OSError as exc:
        result.skipped_reason = f"读不到文件：{exc}"
        return result

    with handle:
        reader = csv.DictReader(handle)
        fields = [str(name) for name in (reader.fieldnames or [])]
        if not fields:
            result.skipped_reason = "空文件"
            return result
        if "magnets" not in fields:
            result.total = sum(1 for _ in reader)
            result.rows = result.total
            result.skipped_reason = "没有 magnets 列"
            return result

        seen_keys: set[LookupKey] = set()
        to_check: dict[LookupKey, str] = {}
        for row in reader:
            result.total += 1
            link = first_link(row.get("magnets"))
            fingerprint = magnet_fingerprint(link) if link else ""
            if not fingerprint:
                result.invalid += 1
                continue
            if not str(row.get("magnet_hash") or "").strip():
                result.normalized += 1
            key = _lookup_key(row, fingerprint, source_site)
            if not key[0]:
                continue
            if key in seen_keys:
                result.duplicated += 1
                continue
            seen_keys.add(key)
            if lookup is not None:
                to_check[key] = link

    seen_keys.clear()
    if prime_sites is not None and to_check:
        sites = list(dict.fromkeys(key[2] for key in to_check if key[2]))
        indexed_sites = prime_sites(sites) if sites else set()
        to_check = {key: link for key, link in to_check.items() if key[2] in indexed_sites}
    checks = _run_lookups(to_check, result, lookup=lookup, workers=workers, progress=progress)
    existing = {key for key, found in checks.items() if found}
    result.checked = bool(checks)
    result.existing = len(existing)
    result.rows = result.total - result.duplicated - result.existing
    for key in to_check:
        if key in existing and key[0] not in result.existing_codes:
            result.existing_codes.append(key[0])
            if len(result.existing_codes) == 20:
                break

    if not (result.normalized or result.duplicated or result.existing):
        return result

    out = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", prefix="prepared-", suffix=".csv",
        dir=tmp_dir or path.parent, delete=False,
    )
    output = Path(out.name)
    try:
        with out, _open_text(path) as handle:
            writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for row in csv.DictReader(handle):
                link = first_link(row.get("magnets"))
                fingerprint = magnet_fingerprint(link) if link else ""
                key = _lookup_key(row, fingerprint, source_site)
                if fingerprint and key[0]:
                    if key in existing or key in seen_keys:
                        continue
                    seen_keys.add(key)
                if fingerprint and not str(row.get("magnet_hash") or "").strip():
                    row["magnet_hash"] = fingerprint
                writer.writerow(row)
    except Exception:
        output.unlink(missing_ok=True)
        raise
    result.path = output
    return result


def _run_lookups(
    to_check: dict[LookupKey, str],
    result: PrepareResult,
    *,
    lookup: Lookup | None,
    workers: int,
    progress: Callable[[int, int], None] | None = None,
) -> dict[LookupKey, bool]:
    """并发执行预检；任一查询报错就整体放弃预检（结果交回 momo 自己判重）。"""
    if lookup is None or not to_check:
        return {}

    def check(key: LookupKey, link: str) -> bool:
        return bool(lookup(key[0], link, key[2]))

    total = len(to_check)
    done = 0
    if progress is not None:
        _safe_progress(progress, 0, total)

    try:
        if workers > 1 and total > 1:
            with ThreadPoolExecutor(max_workers=max(1, min(workers, total))) as pool:
                futures = {
                    pool.submit(check, key, link): key
                    for key, link in to_check.items()
                }
                checks: dict[LookupKey, bool] = {}
                for future in as_completed(futures):
                    checks[futures[future]] = bool(future.result())
                    done += 1
                    if progress is not None and (done % 25 == 0 or done == total):
                        _safe_progress(progress, done, total)
        else:
            checks = {}
            for key, link in to_check.items():
                checks[key] = check(key, link)
                done += 1
                if progress is not None and (done % 25 == 0 or done == total):
                    _safe_progress(progress, done, total)
    except Exception:  # noqa: BLE001 - 预检失败不影响导入
        logger.warning("magnet import precheck failed, skipping precheck", exc_info=True)
        result.skipped_reason = "预检失败"
        return {}

    if progress is not None and done < total:
        _safe_progress(progress, total, total)
    return checks


def _safe_progress(progress: Callable[[int, int], None], done: int, total: int) -> None:
    try:
        progress(done, total)
    except Exception:  # noqa: BLE001
        logger.debug("precheck progress callback failed", exc_info=True)
