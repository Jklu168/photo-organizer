#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
照片整理工具 photo_organizer.py
================================

功能：
1. 讀取照片 EXIF（拍攝日期、GPS），將「直接含有照片的資料夾」規劃重新命名為「年-月-地點」
   （例如 2023-05-臺北市信義區）。地點以 geopy + Nominatim 反查為繁體中文，含本機 JSON 快取、
   每秒最多 1 次請求的限制，離線或無 GPS 時退回「未知地點」。
2. （可選）將保留的照片重新命名為 YYYYMMDD_HHMMSS.ext（同一秒的連拍加 _01、_02）。
3. 以 imagehash 感知雜湊（預設 phash）找出完全相同或相似的重複照片；每組保留最佳的一張
   （解析度最高 → 檔案最大 → 檔名最早），其餘規劃移入 <根目錄>/待刪/<年份>/。
4. 分年處理：可先掃描年份，再選擇單一年份處理，或選擇「全部年份（依序分年）」。
5. 預設只產生並印出計畫（先印計畫不執行），不會修改、重新命名或移動任何檔案或資料夾；
   必須明確加上 --execute（命令列）或按下「確認並執行計畫」（圖形介面，會跳出確認視窗）才會執行。
6. 提供 Tkinter（ttk）繁體中文圖形介面與命令列介面。

使用方式：
    python photo_organizer.py                                   # 開啟圖形介面
    python photo_organizer.py --root "D:/照片" --scan-years      # 列出可用年份
    python photo_organizer.py --root "D:/照片" --year 2023       # 只產生 2023 年的計畫（不執行）
    python photo_organizer.py --root "D:/照片" --year 2023 --execute   # 產生計畫後執行
    python photo_organizer.py --root "D:/照片" --year all        # 全部年份，依序分年
    python photo_organizer.py --root "D:/照片" --year 2023 --rename-files  # 同時規劃照片重新命名
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

# ---------------------------------------------------------------------------
# 相依套件（缺少時給出清楚的提示）
# ---------------------------------------------------------------------------
try:
    from PIL import Image, ExifTags
except ImportError:  # pragma: no cover
    print("缺少 Pillow，請先執行：pip install -r requirements.txt", file=sys.stderr)
    raise

try:
    import imagehash
except ImportError:  # pragma: no cover
    imagehash = None

# 選用：支援 HEIC / HEIF（iPhone 照片）
try:
    import pillow_heif  # type: ignore

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except Exception:  # pragma: no cover
    HEIF_SUPPORTED = False

# 避免超大圖片被當成解壓縮炸彈而拒絕開啟
Image.MAX_IMAGE_PIXELS = None

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------
APP_NAME = "照片整理工具"
PENDING_DIR_NAME = "待刪"          # 重複照片的目的地資料夾名稱
UNKNOWN_LOCATION = "未知地點"
ALL_YEARS_LABEL = "全部年份（依序分年）"
DEFAULT_THRESHOLD = 5
CACHE_FILENAME = ".photo_organizer_geocache.json"
NOMINATIM_USER_AGENT = "photo-organizer-zh-tw/1.0 (personal photo library tool)"

BASE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
HEIF_EXTENSIONS = {".heic", ".heif"}

ProgressCB = Optional[Callable[[str, int, int], None]]


def image_extensions() -> set:
    """回傳目前環境可處理的副檔名集合（有安裝 pillow-heif 才包含 HEIC）。"""
    exts = set(BASE_EXTENSIONS)
    if HEIF_SUPPORTED:
        exts |= HEIF_EXTENSIONS
    return exts


def is_image_file(path: Path) -> bool:
    return path.suffix.lower() in image_extensions()


# ---------------------------------------------------------------------------
# 資料結構
# ---------------------------------------------------------------------------
@dataclass
class PhotoInfo:
    """單張照片的資訊。"""

    path: Path
    folder: Path
    dt: datetime
    date_source: str          # exif / mtime / filename / now
    gps: Optional[tuple]      # (緯度, 經度) 或 None
    width: int = 0
    height: int = 0
    size: int = 0
    location: Optional[str] = None
    phash: object = None
    error: Optional[str] = None

    @property
    def year(self) -> int:
        return self.dt.year

    @property
    def year_month(self) -> str:
        return f"{self.dt.year:04d}-{self.dt.month:02d}"

    @property
    def pixels(self) -> int:
        return self.width * self.height


@dataclass
class FolderRename:
    """資料夾重新命名計畫。"""

    src: Path
    new_name: str
    year: int
    year_month: str
    location: str
    photo_count: int
    note: str = ""

    @property
    def dst(self) -> Path:
        return self.src.parent / self.new_name


@dataclass
class DuplicateMove:
    """重複照片移動計畫。"""

    src: Path
    dst: Path
    keep: Path
    year: int
    distance: int
    group_id: int


@dataclass
class FileRename:
    """單張照片重新命名計畫（在原資料夾內改名）。"""

    src: Path
    new_name: str
    year: int
    note: str = ""

    @property
    def dst(self) -> Path:
        return self.src.parent / self.new_name


@dataclass
class Plan:
    """完整的整理計畫。"""

    root: Path
    years: list                      # 本次處理的年份（已排序）
    year_label: str
    threshold: int
    geocode_enabled: bool
    renames: list = field(default_factory=list)        # list[FolderRename]
    unchanged_folders: list = field(default_factory=list)  # list[tuple[Path, str]]
    moves: list = field(default_factory=list)          # list[DuplicateMove]
    file_renames: list = field(default_factory=list)   # list[FileRename]
    rename_files: bool = False                         # 是否同時重新命名照片
    photos_by_year: dict = field(default_factory=dict)  # year -> count
    folders_by_year: dict = field(default_factory=dict)  # year -> count
    warnings: list = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)


# ---------------------------------------------------------------------------
# EXIF 讀取
# ---------------------------------------------------------------------------
_EXIF_DATE_FORMATS = ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%d")


def _parse_exif_datetime(value) -> Optional[datetime]:
    """解析 EXIF 日期字串，失敗回傳 None。"""
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "ignore")
        except Exception:
            return None
    text = str(value).strip().strip("\x00").strip()
    if not text or text.startswith("0000"):
        return None
    for fmt in _EXIF_DATE_FORMATS:
        try:
            dt = datetime.strptime(text[: len(datetime.now().strftime(fmt))], fmt)
            if 1900 <= dt.year <= 2100:
                return dt
        except ValueError:
            continue
    # 寬鬆解析：抓出前三個數字
    m = re.match(r"(\d{4})[:\-/](\d{1,2})[:\-/](\d{1,2})", text)
    if m:
        try:
            y, mo, d = (int(x) for x in m.groups())
            if 1900 <= y <= 2100:
                return datetime(y, mo, d)
        except ValueError:
            return None
    return None


def _rational_to_float(value) -> Optional[float]:
    """將 EXIF 有理數（IFDRational、(分子, 分母)、數字）轉成 float。"""
    try:
        if isinstance(value, tuple) and len(value) == 2:
            num, den = value
            return float(num) / float(den) if float(den) != 0 else None
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except Exception:
        return None


def _dms_to_degrees(dms, ref) -> Optional[float]:
    """將 (度, 分, 秒) 轉為十進位度數，並依 N/S/E/W 決定正負號。"""
    if dms is None:
        return None
    try:
        if isinstance(dms, (int, float)) or not hasattr(dms, "__len__"):
            deg = _rational_to_float(dms)
            if deg is None:
                return None
            parts = [deg, 0.0, 0.0]
        else:
            vals = list(dms)
            if len(vals) == 1:
                parts = [_rational_to_float(vals[0]), 0.0, 0.0]
            else:
                parts = [_rational_to_float(v) for v in vals[:3]]
                while len(parts) < 3:
                    parts.append(0.0)
        if any(p is None for p in parts):
            return None
        deg = parts[0] + parts[1] / 60.0 + parts[2] / 3600.0
    except Exception:
        return None
    if isinstance(ref, bytes):
        ref = ref.decode("ascii", "ignore")
    ref = str(ref or "").strip().upper()
    if ref.startswith(("S", "W")):
        deg = -deg
    return deg


def extract_gps(gps_ifd: dict) -> Optional[tuple]:
    """從 GPS IFD 取出 (緯度, 經度)；無有效座標時回傳 None。"""
    if not gps_ifd:
        return None
    lat = _dms_to_degrees(gps_ifd.get(2), gps_ifd.get(1))
    lon = _dms_to_degrees(gps_ifd.get(4), gps_ifd.get(3))
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if abs(lat) < 1e-9 and abs(lon) < 1e-9:  # (0, 0) 通常代表無效資料
        return None
    return (lat, lon)


# 檔名日期的合理年份範圍
FILENAME_YEAR_MIN = 1990
FILENAME_YEAR_MAX = 2099

# 1) 2023-05-10 14.20.30、Screen Shot 2024-03-01 at 14.20.30、2023_05_10_14_20_30
_FN_SEP_DATETIME = re.compile(
    r"(?<!\d)(\d{4})[-._](\d{2})[-._](\d{2})"          # 日期
    r"(?:[ _T-]+(?:at[ _]+)?)(\d{2})[-._:]?(\d{2})[-._:]?(\d{2})"  # 時間
    r"(?!\d)"
)
# 2) 20260301_131216599_iOS、IMG_20230510_142030、PXL_20240102_093015123、Screenshot_20240102-093015、20230510142030
_FN_COMPACT_DATETIME = re.compile(
    r"(?<!\d)(\d{4})(\d{2})(\d{2})[_\- ]?(\d{2})(\d{2})(\d{2})(?:\d{1,6})?(?!\d)"
)
# 3) 只有日期：2023-05-10、2023.05.10、20230510_trip
_FN_SEP_DATE = re.compile(r"(?<!\d)(\d{4})[-._](\d{2})[-._](\d{2})(?!\d)")
_FN_COMPACT_DATE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)")


def _valid_filename_datetime(y, mo, d, hh=0, mm=0, ss=0) -> Optional[datetime]:
    try:
        y, mo, d, hh, mm, ss = int(y), int(mo), int(d), int(hh), int(mm), int(ss)
        if not (FILENAME_YEAR_MIN <= y <= FILENAME_YEAR_MAX):
            return None
        return datetime(y, mo, d, hh, mm, ss)  # 無效的月日時分秒會丟出 ValueError
    except (TypeError, ValueError):
        return None


def parse_datetime_from_filename(name) -> Optional[datetime]:
    """
    從原始檔名擷取日期時間；找不到合理日期時回傳 None。

    支援：
    * YYYYMMDD[_ -]HHMMSS（後面可接毫秒，例如 20260301_131216599_iOS）
    * YYYY[-._]MM[-._]DD 加時間（例如 2023-05-10 14.20.30、Screen Shot 2024-03-01 at 14.20.30）
    * 只有日期 YYYYMMDD 或 YYYY[-._]MM[-._]DD（時間視為 00:00:00）
    數字前後不可緊接其他數字，避免把任意長數字誤判為日期；年份須在 1990–2099，且日期時間須合法。
    """
    stem = Path(str(name)).name
    stem = os.path.splitext(stem)[0]
    # 先找「日期 + 時間」
    for rx in (_FN_SEP_DATETIME, _FN_COMPACT_DATETIME):
        for m in rx.finditer(stem):
            dt = _valid_filename_datetime(*m.groups())
            if dt is not None:
                return dt
    # 再找只有日期的
    for rx in (_FN_SEP_DATE, _FN_COMPACT_DATE):
        for m in rx.finditer(stem):
            dt = _valid_filename_datetime(*m.groups())
            if dt is not None:
                return dt
    return None


def _read_mtime(path: Path) -> tuple:
    """回傳 (修改時間或 None, 檔案大小)。修改時間無法讀取或 <= 0 時視為無效。"""
    try:
        stat = path.stat()
    except OSError:
        return None, 0
    size = stat.st_size
    try:
        if stat.st_mtime is None or stat.st_mtime <= 0:
            return None, size
        return datetime.fromtimestamp(stat.st_mtime), size
    except (OSError, OverflowError, ValueError):
        return None, size


def read_photo_metadata(path: Path) -> PhotoInfo:
    """讀取單張照片的日期、GPS、尺寸與檔案大小。"""
    mtime, size = _read_mtime(path)

    # 先暫以修改時間填入，稍後依優先順序決定最終日期
    info = PhotoInfo(path=path, folder=path.parent, dt=mtime or datetime.now(), date_source="mtime", gps=None, size=size)
    try:
        with Image.open(path) as img:
            info.width, info.height = img.size
            exif = img.getexif()
            exif_ifd = {}
            gps_ifd = {}
            try:
                exif_ifd = exif.get_ifd(ExifTags.IFD.Exif) or {}
            except Exception:
                exif_ifd = {}
            try:
                gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo) or {}
            except Exception:
                gps_ifd = {}
            # 日期優先順序：DateTimeOriginal → DateTimeDigitized → DateTime → 檔案修改時間 → 檔名日期 → 現在時間
            candidates = [
                exif_ifd.get(ExifTags.Base.DateTimeOriginal),
                exif_ifd.get(ExifTags.Base.DateTimeDigitized),
                exif.get(ExifTags.Base.DateTime),
                exif_ifd.get(ExifTags.Base.DateTime),
            ]
            for cand in candidates:
                dt = _parse_exif_datetime(cand)
                if dt is not None:
                    info.dt = dt
                    info.date_source = "exif"
                    break
            info.gps = extract_gps(dict(gps_ifd) if gps_ifd else {})
    except Exception as exc:  # 無法開啟的檔案：仍依下列順序決定日期，但不參與雜湊比對
        info.error = f"{type(exc).__name__}: {exc}"

    # 沒有 EXIF 日期時：原檔案修改時間 → 原檔名中的日期 → 現在時間
    if info.date_source != "exif":
        if mtime is not None:
            info.dt = mtime
            info.date_source = "mtime"
        else:
            fn_dt = parse_datetime_from_filename(path.name)
            if fn_dt is not None:
                info.dt = fn_dt
                info.date_source = "filename"
            else:
                info.dt = datetime.now()
                info.date_source = "now"
    return info


# ---------------------------------------------------------------------------
# 反向地理編碼（GPS → 繁體中文地點）
# ---------------------------------------------------------------------------
class Geocoder:
    """
    以 Nominatim 將 GPS 座標轉為繁體中文地點名稱。

    * enabled=False 時完全不連網，直接回傳「未知地點」。
    * 快取以四捨五入到小數第 3 位（約 100 公尺）的座標為鍵。
    * 快取預設只放在記憶體；只有在執行計畫時才寫入 JSON 檔，確保預覽模式不會寫入任何檔案。
    * 兩次線上請求之間至少間隔 min_interval 秒（預設 1 秒）。
    """

    def __init__(
        self,
        enabled: bool = True,
        cache_path: Optional[Path] = None,
        min_interval: float = 1.0,
        timeout: float = 10.0,
        lookup: Optional[Callable[[float, float], Optional[str]]] = None,
    ):
        self.enabled = enabled
        self.cache_path = Path(cache_path) if cache_path else None
        self.min_interval = min_interval
        self.timeout = timeout
        self.cache: dict = {}
        self.memory_only: dict = {}   # 查詢失敗的結果只記在記憶體，不快取到檔案
        self._lookup = lookup         # 可注入自訂查詢函式（測試用）
        self._geolocator = None
        self._last_request = 0.0
        self.online_failed = False    # 一旦連線失敗，本次執行不再嘗試連網
        self.dirty = False
        self.stats = Counter()
        self._load_cache()

    # ----- 快取 -----
    @staticmethod
    def _key(lat: float, lon: float) -> str:
        return f"{round(lat, 3):.3f},{round(lon, 3):.3f}"

    def _load_cache(self) -> None:
        if self.cache_path and self.cache_path.is_file():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.cache = {str(k): str(v) for k, v in data.items()}
            except Exception:
                self.cache = {}

    def save_cache(self) -> None:
        """將快取寫入 JSON 檔（只應在執行計畫時呼叫）。"""
        if not self.cache_path or not self.dirty:
            return
        try:
            tmp = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.cache_path)
            self.dirty = False
        except Exception:
            pass

    # ----- 查詢 -----
    def _nominatim_lookup(self, lat: float, lon: float) -> Optional[str]:
        from geopy.geocoders import Nominatim  # 延遲載入

        if self._geolocator is None:
            self._geolocator = Nominatim(user_agent=NOMINATIM_USER_AGENT, timeout=self.timeout)
        # 速率限制：每秒最多 1 次
        wait = self.min_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            result = self._geolocator.reverse((lat, lon), language="zh-TW", zoom=12, addressdetails=True)
        finally:
            self._last_request = time.monotonic()
        if result is None:
            return None
        address = (result.raw or {}).get("address", {}) if hasattr(result, "raw") else {}
        name = concise_location_name(address)
        if not name and getattr(result, "address", None):
            name = str(result.address).split(",")[0].strip()
        return name or None

    def locate(self, gps: Optional[tuple]) -> str:
        """回傳地點名稱；無 GPS、停用或失敗時回傳「未知地點」。"""
        if not gps:
            return UNKNOWN_LOCATION
        lat, lon = gps
        key = self._key(lat, lon)
        if key in self.cache:
            self.stats["cache"] += 1
            return self.cache[key]
        if key in self.memory_only:
            return self.memory_only[key]
        if not self.enabled or self.online_failed:
            self.stats["skipped"] += 1
            return UNKNOWN_LOCATION
        lookup = self._lookup or self._nominatim_lookup
        try:
            name = lookup(lat, lon)
            self.stats["online"] += 1
        except ImportError:
            self.online_failed = True
            self.stats["failed"] += 1
            return UNKNOWN_LOCATION
        except Exception:
            # 離線、逾時或服務錯誤：本次之後不再連網，避免每張照片都等待逾時
            self.online_failed = True
            self.stats["failed"] += 1
            return UNKNOWN_LOCATION
        if name:
            name = sanitize_name(name) or UNKNOWN_LOCATION
            self.cache[key] = name
            self.dirty = True
            return name
        self.memory_only[key] = UNKNOWN_LOCATION
        return UNKNOWN_LOCATION


def concise_location_name(address: dict) -> str:
    """
    從 Nominatim 的 address 欄位組合出簡短的地點名稱：
    「縣市 + 鄉鎮市區」（例如 臺北市信義區）；沒有更細的資料時退回縣市、縣或國家。
    """
    if not address:
        return ""
    city = (
        address.get("city")
        or address.get("town")
        or address.get("municipality")
        or address.get("county")
        or address.get("state")
        or ""
    )
    district = ""
    for key in ("city_district", "district", "suburb", "borough", "town", "village", "township", "quarter", "neighbourhood"):
        val = address.get(key)
        if val and val != city:
            district = val
            break
    if not city and not district:
        city = address.get("country") or ""
    name = f"{city}{district}".strip().replace(" ", "")
    # 部分地區會回傳「中文＋英文」並列名稱（例如「悉尼Sydney」），只保留中文部分
    if re.search(r"[\u4e00-\u9fff]", name):
        stripped = re.sub(r"[A-Za-z]+", "", name).strip()
        if stripped:
            name = stripped
    return name


# ---------------------------------------------------------------------------
# 檔名處理
# ---------------------------------------------------------------------------
_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def sanitize_name(name: str) -> str:
    """移除 Windows / macOS / Linux 不允許的檔名字元，並去除結尾的點與空白。"""
    name = _INVALID_CHARS.sub("", str(name))
    name = re.sub(r"\s+", "", name)
    name = name.strip(". ")
    if name.upper() in _RESERVED_NAMES:
        name = f"_{name}"
    return name


def _norm(name: str) -> str:
    """用於比較名稱是否衝突（不分大小寫，相容 Windows / macOS）。"""
    return name.casefold()


def unique_destination(dest_dir: Path, filename: str, taken: set) -> Path:
    """
    在 dest_dir 中找出不衝突的檔名：若 filename 已存在（或已被本次計畫占用），
    依序改用 名稱_1.副檔名、名稱_2.副檔名 …
    """
    stem, ext = os.path.splitext(filename)
    candidate = filename
    i = 1
    while (dest_dir / candidate).exists() or _norm(str(dest_dir / candidate)) in taken:
        candidate = f"{stem}_{i}{ext}"
        i += 1
    taken.add(_norm(str(dest_dir / candidate)))
    return dest_dir / candidate


# ---------------------------------------------------------------------------
# 掃描
# ---------------------------------------------------------------------------
def _is_pending_dir(name: str) -> bool:
    return name == PENDING_DIR_NAME


def iter_photo_files(root: Path) -> Iterable[Path]:
    """走訪根目錄下所有照片檔，略過「待刪」資料夾與隱藏資料夾。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _is_pending_dir(d) and not d.startswith("."))
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if is_image_file(p) and not fn.startswith("."):
                yield p


def scan_photos(root: Path, progress: ProgressCB = None, cancel: Optional[threading.Event] = None) -> list:
    """讀取根目錄下所有照片的中繼資料。"""
    files = list(iter_photo_files(root))
    photos = []
    total = len(files)
    for i, p in enumerate(files, 1):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("已取消")
        photos.append(read_photo_metadata(p))
        if progress and (i % 20 == 0 or i == total):
            progress("讀取照片資訊", i, total)
    return photos


_YEAR_IN_NAME = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def scan_years(root: Path, photos: Optional[list] = None) -> list:
    """
    列出根目錄中可用的年份：來自照片的拍攝日期（EXIF 或修改時間），
    以及資料夾名稱中出現的年份（例如「2023旅遊」）。
    """
    root = Path(root)
    years = set()
    if photos is None:
        photos = scan_photos(root)
    for ph in photos:
        years.add(ph.year)
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = [d for d in dirnames if not _is_pending_dir(d) and not d.startswith(".")]
        for d in dirnames:
            for m in _YEAR_IN_NAME.finditer(d):
                years.add(int(m.group(1)))
    return sorted(years)


def photo_folders(photos: list) -> dict:
    """依資料夾分組照片：{資料夾路徑: [PhotoInfo, ...]}。"""
    groups = defaultdict(list)
    for ph in photos:
        groups[ph.folder].append(ph)
    return dict(groups)


def folder_year(folder_photos: list) -> int:
    """資料夾的代表年份：取出現次數最多的「年-月」所屬年份（同分取較早者）。"""
    return int(representative_year_month(folder_photos)[:4])


def _most_common_stable(values: list):
    """出現次數最多者；同分時取排序較前者（穩定、可重現）。"""
    counts = Counter(values)
    best = max(counts.values())
    return sorted(v for v, c in counts.items() if c == best)[0]


def representative_year_month(folder_photos: list) -> str:
    return _most_common_stable([p.year_month for p in folder_photos])


def representative_location(folder_photos: list) -> str:
    """
    資料夾的代表地點：取出現次數最多的地點；若「未知地點」與其他地點同分，優先選有名稱的地點。
    """
    counts = Counter(p.location or UNKNOWN_LOCATION for p in folder_photos)
    best = max(counts.values())
    top = sorted(v for v, c in counts.items() if c == best)
    known = [v for v in top if v != UNKNOWN_LOCATION]
    return known[0] if known else top[0]


# ---------------------------------------------------------------------------
# 重複照片偵測
# ---------------------------------------------------------------------------
def compute_hash(path: Path):
    """計算照片的感知雜湊（phash）。"""
    if imagehash is None:
        raise RuntimeError("缺少 ImageHash 套件，請先執行：pip install -r requirements.txt")
    with Image.open(path) as img:
        try:
            from PIL import ImageOps

            img = ImageOps.exif_transpose(img)  # 依 EXIF 方向轉正，旋轉過的副本也能比對
        except Exception:
            pass
        return imagehash.phash(img.convert("RGB"))


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def find_duplicate_groups(photos: list, threshold: int, progress: ProgressCB = None,
                          cancel: Optional[threading.Event] = None) -> list:
    """
    以 phash 漢明距離找出重複群組（距離 <= threshold 視為重複，並以連通方式合併）。
    回傳 [(群組照片清單, {(i, j): 距離}), ...]，群組內至少 2 張。
    """
    usable = [p for p in photos if p.error is None]
    total = len(usable)
    for i, p in enumerate(usable, 1):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("已取消")
        if p.phash is None:
            try:
                p.phash = compute_hash(p.path)
            except Exception as exc:
                p.error = f"無法計算雜湊：{exc}"
        if progress and (i % 10 == 0 or i == total):
            progress("計算照片雜湊", i, total)
    usable = [p for p in usable if p.phash is not None]
    n = len(usable)
    uf = _UnionFind(n)
    distances = {}
    for i in range(n):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("已取消")
        for j in range(i + 1, n):
            d = int(usable[i].phash - usable[j].phash)
            if d <= threshold:
                uf.union(i, j)
                distances[(i, j)] = d
        if progress and n and (i % 50 == 0 or i == n - 1):
            progress("比對重複照片", i + 1, n)
    clusters = defaultdict(list)
    for i in range(n):
        clusters[uf.find(i)].append(i)
    groups = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        members.sort()
        dist = {(a, b): d for (a, b), d in distances.items() if a in members and b in members}
        groups.append(([usable[k] for k in members], members, dist))
    groups.sort(key=lambda g: str(g[0][0].path))
    return groups


def choose_best(group: list) -> PhotoInfo:
    """保留最佳照片：解析度（像素數）最高 → 檔案最大 → 檔名最早（最後以完整路徑決定）。"""
    return sorted(group, key=lambda p: (-p.pixels, -p.size, p.path.name, str(p.path)))[0]


# ---------------------------------------------------------------------------
# 產生計畫
# ---------------------------------------------------------------------------
def build_plan(
    root: Path,
    years: Optional[list] = None,
    threshold: int = DEFAULT_THRESHOLD,
    geocode: bool = True,
    geocoder: Optional[Geocoder] = None,
    progress: ProgressCB = None,
    cancel: Optional[threading.Event] = None,
    photos: Optional[list] = None,
    rename_files: bool = False,
) -> Plan:
    """
    產生整理計畫（唯讀，不會修改任何檔案）。

    years=None 代表全部年份（依序分年）。
    """
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"找不到資料夾：{root}")
    if threshold < 0:
        raise ValueError("相似度門檻不可為負數")

    if photos is None:
        photos = scan_photos(root, progress, cancel)
    if geocoder is None:
        geocoder = Geocoder(enabled=geocode, cache_path=root / CACHE_FILENAME)
    geocoder.enabled = geocode

    # 反向地理編碼
    gps_photos = [p for p in photos if p.gps]
    for i, p in enumerate(photos, 1):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("已取消")
        if p.location is None:
            p.location = geocoder.locate(p.gps) if p.gps else UNKNOWN_LOCATION
        if progress and gps_photos and (i % 5 == 0 or i == len(photos)):
            progress("查詢地點" if geocode else "整理地點", i, len(photos))

    folders = photo_folders(photos)
    # 根目錄本身不重新命名；「待刪」已在掃描時排除
    folder_years = {f: folder_year(ps) for f, ps in folders.items()}

    all_years = sorted(set(folder_years.values()) | {p.year for p in photos})
    if years is None:
        target_years = all_years
        label = ALL_YEARS_LABEL
    else:
        target_years = sorted(set(int(y) for y in years))
        label = "、".join(str(y) for y in target_years)

    plan = Plan(root=root, years=target_years, year_label=label, threshold=threshold, geocode_enabled=geocode,
                rename_files=rename_files)
    for p in photos:
        if p.error:
            plan.warnings.append(f"無法完整讀取：{p.path}（{p.error}）")
    if geocode and geocoder.online_failed:
        plan.warnings.append("線上地點查詢失敗（可能離線或服務無法使用），相關照片以「未知地點」處理。")
    if not geocode:
        plan.warnings.append("已停用線上地點查詢：只有快取中已有的座標能取得地點，其餘為「未知地點」。")

    # ----- 資料夾重新命名 -----
    # 先計算所有資料夾的目標名稱（包含非本次年份的資料夾，以便正確判斷名稱衝突）
    desired = {}
    for f, ps in folders.items():
        if f == root:
            continue
        ym = representative_year_month(ps)
        loc = sanitize_name(representative_location(ps)) or UNKNOWN_LOCATION
        desired[f] = (f"{ym}-{loc}", ym, loc)

    renames_by_parent = defaultdict(list)
    for f in desired:
        if folder_years[f] in target_years:
            renames_by_parent[f.parent].append(f)

    final_names = {}  # 資料夾 -> 最終名稱（本次會改名者）
    for parent, flist in renames_by_parent.items():
        flist.sort(key=lambda x: x.name)
        try:
            existing = {c.name for c in parent.iterdir()}
        except OSError:
            existing = set()
        moving = set(flist)
        # 不會被移走的名稱：其他檔案／資料夾，以及本次不改名的資料夾
        occupied = {_norm(n) for n in existing if (parent / n) not in moving}
        for f in flist:
            base = desired[f][0]
            if f.name == base:
                final_names[f] = f.name
                occupied.add(_norm(f.name))
                continue
            candidate = base
            k = 2
            while _norm(candidate) in occupied:
                candidate = f"{base}-{k}"
                k += 1
            final_names[f] = candidate
            occupied.add(_norm(candidate))

    for year in target_years:
        year_folders = [f for f in folders if folder_years[f] == year]
        plan.folders_by_year[year] = len(year_folders)
        plan.photos_by_year[year] = sum(1 for p in photos if p.year == year)
        for f in sorted(year_folders, key=str):
            if f == root:
                plan.unchanged_folders.append((f, "根目錄本身不重新命名", year))
                continue
            new_name, ym, loc = desired[f]
            final = final_names.get(f, new_name)
            if final == f.name:
                plan.unchanged_folders.append((f, "名稱已正確" if final == new_name else "維持原名", year))
                continue
            note = "" if final == new_name else f"名稱衝突，改用 {final}"
            plan.renames.append(FolderRename(src=f, new_name=final, year=year, year_month=ym,
                                             location=loc, photo_count=len(folders[f]), note=note))

    # ----- 重複照片 -----
    taken_dest = set()
    group_counter = 0
    for year in target_years:
        year_photos = [p for p in photos if p.year == year]
        groups = find_duplicate_groups(year_photos, threshold, progress, cancel)
        for group, members, dist in groups:
            group_counter += 1
            best = choose_best(group)
            keep_idx = members[group.index(best)]
            for p, idx in zip(group, members):
                if p is best:
                    continue
                d = dist.get((min(idx, keep_idx), max(idx, keep_idx)))
                if d is None:
                    # 透過其他照片間接相連：取與群組中任一張的最小距離
                    ds = [v for (a, b), v in dist.items() if idx in (a, b)]
                    d = min(ds) if ds else -1
                dest_dir = root / PENDING_DIR_NAME / str(year)
                dst = unique_destination(dest_dir, p.path.name, taken_dest)
                plan.moves.append(DuplicateMove(src=p.path, dst=dst, keep=best.path, year=year,
                                                distance=d, group_id=group_counter))
    # ----- 照片重新命名（YYYYMMDD_HHMMSS.ext） -----
    if rename_files:
        moved_srcs = {m.src for m in plan.moves}
        plan.file_renames = plan_file_renames(photos, moved_srcs, set(target_years))

    plan._geocoder = geocoder  # 供執行時儲存快取
    return plan


def _split_ext_lower(name: str) -> tuple:
    stem, ext = os.path.splitext(name)
    return stem, ext.lower()


def plan_file_renames(photos: list, moved_srcs: set, target_years: set) -> list:
    """
    規劃保留照片的重新命名：YYYYMMDD_HHMMSS.<小寫副檔名>。

    * 只處理本次年份的照片；要移到「待刪」的重複照片不改名（移過去時保留原檔名，方便追溯）。
    * 同一資料夾中同一秒（且副檔名相同）有多張保留照片時（例如連拍），依原檔名排序加上 _01、_02 …
    * 目標名稱已被「不會被改名或移走」的檔案占用時，改用下一個可用的 _NN 後綴。
    * 已經是目標名稱的照片不列入計畫（不變更）。
    """
    result = []
    by_folder = defaultdict(list)
    for ph in photos:
        by_folder[ph.folder].append(ph)

    for folder in sorted(by_folder, key=str):
        folder_photos = by_folder[folder]
        staying = [ph for ph in folder_photos if ph.path not in moved_srcs]
        candidates = [ph for ph in staying if ph.year in target_years]
        if not candidates:
            continue
        renaming = {ph.path for ph in candidates}

        # 執行照片改名前，重複照片已移走；仍留在資料夾、且本身不會改名的項目占用其名稱
        try:
            existing = [c.name for c in folder.iterdir()]
        except OSError:
            existing = []
        moved_names = {_norm(ph.path.name) for ph in folder_photos if ph.path in moved_srcs}
        occupied = set()
        for name in existing:
            if _norm(name) in moved_names:
                continue
            if any(_norm(ph.path.name) == _norm(name) for ph in candidates):
                continue  # 會被改名的照片，其原名稱將被釋放
            occupied.add(_norm(name))

        # 依「同一秒 + 副檔名」分組
        groups = defaultdict(list)
        for ph in candidates:
            _, ext = _split_ext_lower(ph.path.name)
            groups[(ph.dt.strftime("%Y%m%d_%H%M%S"), ext)].append(ph)

        assigned = set(occupied)
        planned = []
        for (stamp, ext), members in sorted(groups.items()):
            members.sort(key=lambda ph: (ph.path.name, str(ph.path)))
            burst = len(members) > 1
            for i, ph in enumerate(members, 1):
                if burst:
                    name = f"{stamp}_{i:02d}{ext}"
                    k = i
                else:
                    name = f"{stamp}{ext}"
                    k = 0
                # 目標名稱被占用（且不是自己目前的名稱）時，改用下一個 _NN
                while _norm(name) in assigned and _norm(name) != _norm(ph.path.name):
                    k += 1
                    name = f"{stamp}_{k:02d}{ext}"
                assigned.add(_norm(name))
                planned.append((ph, name, burst))

        for ph, name, burst in planned:
            if name == ph.path.name:
                continue  # 已是目標名稱
            note = ""
            if burst:
                note = "連拍同秒，加序號"
            elif _split_ext_lower(name)[0] != ph.dt.strftime("%Y%m%d_%H%M%S"):
                note = "目標名稱已被占用，加序號"
            result.append(FileRename(src=ph.path, new_name=name, year=ph.year, note=note))
    result.sort(key=lambda r: (r.year, str(r.src)))
    return result


# ---------------------------------------------------------------------------
# 計畫輸出
# ---------------------------------------------------------------------------
def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def format_plan(plan: Plan, executed: bool = False) -> str:
    """將計畫格式化為清楚的文字（依年份分組）。"""
    root = plan.root
    lines = []
    lines.append("=" * 64)
    lines.append(f"{APP_NAME}：整理計畫" + ("（已執行）" if executed else "（預覽，尚未執行任何變更）"))
    lines.append("=" * 64)
    lines.append(f"根目錄      ：{root}")
    lines.append(f"處理年份    ：{plan.year_label}")
    lines.append(f"相似門檻    ：{plan.threshold}（phash 漢明距離，越小越嚴格）")
    lines.append(f"線上地點查詢：{'開啟（Nominatim zh-TW）' if plan.geocode_enabled else '關閉'}")
    lines.append(f"照片重新命名：{'開啟（YYYYMMDD_HHMMSS）' if plan.rename_files else '關閉'}")
    lines.append(f"產生時間    ：{plan.created_at:%Y-%m-%d %H:%M:%S}")
    lines.append("")

    for year in plan.years:
        renames = [r for r in plan.renames if r.year == year]
        moves = [m for m in plan.moves if m.year == year]
        unchanged = [u for u in plan.unchanged_folders if folder_in_year(u, year, plan)]
        lines.append("-" * 64)
        lines.append(f"【{year} 年】照片 {plan.photos_by_year.get(year, 0)} 張，照片資料夾 {plan.folders_by_year.get(year, 0)} 個")
        lines.append("-" * 64)
        lines.append(f"一、資料夾重新命名（{len(renames)} 個）")
        if renames:
            for r in renames:
                extra = f"  ※ {r.note}" if r.note else ""
                lines.append(f"  [重新命名] {_rel(r.src, root)}  →  {_rel(r.dst, root)}"
                             f"  （{r.photo_count} 張，{r.year_month}，{r.location}）{extra}")
        else:
            lines.append("  （無需重新命名的資料夾）")
        if unchanged:
            for f, why, _y in unchanged:
                lines.append(f"  [不變更]   {_rel(f, root) if f != root else '.'}  （{why}）")
        lines.append("")
        lines.append(f"二、重複照片移至「{PENDING_DIR_NAME}」（{len(moves)} 張）")
        if moves:
            by_group = defaultdict(list)
            for m in moves:
                by_group[m.group_id].append(m)
            for gid, ms in by_group.items():
                lines.append(f"  重複群組 {gid}：保留 {_rel(ms[0].keep, root)}")
                for m in ms:
                    lines.append(f"    [移動] {_rel(m.src, root)}  →  {_rel(m.dst, root)}  （距離 {m.distance}）")
        else:
            lines.append("  （沒有找到重複照片）")
        lines.append("")
        file_renames = [fr for fr in plan.file_renames if fr.year == year]
        if plan.rename_files:
            lines.append(f"三、照片重新命名（{len(file_renames)} 張）")
            if file_renames:
                for fr in file_renames:
                    extra = f"  ※ {fr.note}" if fr.note else ""
                    lines.append(f"  [重新命名] {_rel(fr.src, root)}  →  {fr.new_name}{extra}")
            else:
                lines.append("  （沒有需要重新命名的照片）")
            lines.append("")
            lines.append(f"小計：重新命名 {len(renames)} 個資料夾，移動 {len(moves)} 張重複照片，"
                         f"重新命名 {len(file_renames)} 張照片")
        else:
            lines.append(f"小計：重新命名 {len(renames)} 個資料夾，移動 {len(moves)} 張重複照片")
        lines.append("")

    if plan.warnings:
        lines.append("-" * 64)
        lines.append(f"注意事項（{len(plan.warnings)}）")
        for w in plan.warnings:
            lines.append(f"  ! {w}")
        lines.append("")

    lines.append("=" * 64)
    total_line = f"總計：重新命名 {len(plan.renames)} 個資料夾，移動 {len(plan.moves)} 張重複照片到「{PENDING_DIR_NAME}」"
    if plan.rename_files:
        total_line += f"，重新命名 {len(plan.file_renames)} 張照片"
    lines.append(total_line)
    if not executed:
        lines.append("※ 目前為預覽模式，沒有修改、重新命名或移動任何檔案或資料夾。")
        lines.append("※ 確認無誤後，請按「確認並執行計畫」，或在命令列加上 --execute 執行。")
    lines.append("=" * 64)
    return "\n".join(lines)


def folder_in_year(item, year: int, plan: Plan) -> bool:
    """判斷「不變更」清單中的資料夾是否屬於指定年份（記錄於第三欄，若無則以名稱推測）。"""
    return item[2] == year


# ---------------------------------------------------------------------------
# 執行計畫
# ---------------------------------------------------------------------------
@dataclass
class ExecutionResult:
    renamed: int = 0
    moved: int = 0
    files_renamed: int = 0
    errors: list = field(default_factory=list)
    log: list = field(default_factory=list)


def _depth(path: Path) -> int:
    return len(path.parts)


def execute_plan(plan: Plan, progress: ProgressCB = None) -> ExecutionResult:
    """
    實際執行計畫：
    1. 先移動重複照片到 <根目錄>/待刪/<年份>/（此時資料夾尚未改名，來源路徑仍有效）。
    2. 在原資料夾內重新命名保留的照片（先全部改成暫存名稱，再改成最終名稱，避免互換或占用）。
    3. 最後重新命名資料夾，由深到淺處理，避免父資料夾先改名導致子資料夾路徑失效；
       先改成暫存名稱再改成最終名稱，避免互換名稱時互相覆蓋。
    絕不覆蓋既有檔案。
    """
    result = ExecutionResult()
    root = plan.root
    file_renames = list(getattr(plan, "file_renames", []) or [])
    total = len(plan.moves) + len(plan.renames) + len(file_renames)
    done = 0

    # 1. 移動重複照片
    for m in plan.moves:
        done += 1
        try:
            if not m.src.is_file():
                raise FileNotFoundError("來源檔案不存在（可能已被移動）")
            m.dst.parent.mkdir(parents=True, exist_ok=True)
            dst = m.dst
            if dst.exists():
                dst = unique_destination(dst.parent, m.src.name, set())
            shutil.move(str(m.src), str(dst))
            result.moved += 1
            result.log.append(f"[已移動] {_rel(m.src, root)}  →  {_rel(dst, root)}")
        except Exception as exc:
            result.errors.append(f"移動失敗：{_rel(m.src, root)}（{exc}）")
        if progress:
            progress("移動重複照片", done, total)

    # 2. 重新命名照片（在原資料夾內，兩階段暫存改名）
    by_folder = defaultdict(list)
    for fr in file_renames:
        by_folder[fr.src.parent].append(fr)
    stamp_f = datetime.now().strftime("%Y%m%d%H%M%S")
    fcounter = 0
    for folder in sorted(by_folder, key=str):
        staged_files = []
        for fr in sorted(by_folder[folder], key=lambda x: x.src.name):
            fcounter += 1
            done += 1
            try:
                if not fr.src.is_file():
                    raise FileNotFoundError("來源檔案不存在（可能已被移動）")
                tmp = folder / f".__photo_organizer_tmp_{stamp_f}_{fcounter}{fr.src.suffix}"
                while tmp.exists():
                    tmp = tmp.with_name(tmp.name + "_")
                fr.src.rename(tmp)
                staged_files.append((fr, tmp))
            except Exception as exc:
                result.errors.append(f"照片重新命名失敗：{_rel(fr.src, root)}（{exc}）")
            if progress:
                progress("重新命名照片", done, total)
        for fr, tmp in staged_files:
            try:
                final = fr.dst
                if final.exists():
                    # 計畫產生後才出現的同名檔案：另找不衝突的名稱，絕不覆蓋
                    stem, ext = os.path.splitext(fr.new_name)
                    k = 1
                    while (folder / f"{stem}_{k:02d}{ext}").exists():
                        k += 1
                    final = folder / f"{stem}_{k:02d}{ext}"
                tmp.rename(final)
                result.files_renamed += 1
                result.log.append(f"[已重新命名照片] {_rel(fr.src, root)}  →  {final.name}")
            except Exception as exc:
                try:
                    tmp.rename(fr.src)
                except Exception:
                    pass
                result.errors.append(f"照片重新命名失敗：{_rel(fr.src, root)}（{exc}）")

    # 3. 重新命名資料夾（由深到淺，逐層處理）
    #    子資料夾先完成改名，父資料夾之後才改名，子資料夾的路徑才不會失效。
    #    同一層先全部改成暫存名稱，再改成最終名稱，避免互換名稱時互相覆蓋。
    renames = sorted(plan.renames, key=lambda r: (-_depth(r.src), str(r.src)))
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    depths = sorted({_depth(r.src) for r in renames}, reverse=True)
    counter = 0
    for depth in depths:
        staged = []
        for r in [x for x in renames if _depth(x.src) == depth]:
            counter += 1
            try:
                if not r.src.is_dir():
                    raise FileNotFoundError("來源資料夾不存在")
                tmp = r.src.parent / f".__photo_organizer_tmp_{stamp}_{counter}"
                while tmp.exists():
                    tmp = tmp.with_name(tmp.name + "_")
                r.src.rename(tmp)
                staged.append((r, tmp))
            except Exception as exc:
                done += 1
                result.errors.append(f"重新命名失敗：{_rel(r.src, root)}（{exc}）")
        for r, tmp in staged:
            done += 1
            try:
                final = r.dst
                if final.exists():
                    # 計畫產生後才出現的同名項目：另找不衝突的名稱
                    base = r.new_name
                    k = 2
                    while (r.src.parent / f"{base}-{k}").exists():
                        k += 1
                    final = r.src.parent / f"{base}-{k}"
                tmp.rename(final)
                result.renamed += 1
                result.log.append(f"[已重新命名] {_rel(r.src, root)}  →  {_rel(final, root)}")
            except Exception as exc:
                # 盡量還原暫存名稱
                try:
                    tmp.rename(r.src)
                except Exception:
                    pass
                result.errors.append(f"重新命名失敗：{_rel(r.src, root)}（{exc}）")
            if progress:
                progress("重新命名資料夾", done, total)

    # 儲存地理編碼快取（只有執行時才寫入）
    geocoder = getattr(plan, "_geocoder", None)
    if geocoder is not None:
        geocoder.save_cache()
    return result


def format_execution_result(result: ExecutionResult) -> str:
    lines = ["", "=" * 64, "執行結果", "=" * 64]
    lines.extend(result.log)
    lines.append(f"完成：重新命名 {result.renamed} 個資料夾，移動 {result.moved} 張重複照片，"
                 f"重新命名 {result.files_renamed} 張照片。")
    if result.errors:
        lines.append(f"發生 {len(result.errors)} 個錯誤：")
        lines.extend(f"  ! {e}" for e in result.errors)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 命令列介面
# ---------------------------------------------------------------------------
def parse_year_arg(value: Optional[str]):
    """解析 --year：None、'all'（全部）或年份數字。"""
    if value is None:
        return "unset"
    v = str(value).strip().lower()
    if v in ("all", "全部", "*"):
        return None
    if not re.fullmatch(r"\d{4}", v):
        raise argparse.ArgumentTypeError(f"年份格式錯誤：{value}（請輸入 4 位數年份或 all）")
    return [int(v)]


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="photo_organizer.py",
        description=f"{APP_NAME}：依 EXIF 日期與地點規劃資料夾重新命名（年-月-地點），並找出重複照片移至「待刪」。"
                    "預設只印出計畫，不會修改任何檔案。不加任何參數時開啟圖形介面。",
    )
    p.add_argument("--root", help="照片根目錄")
    p.add_argument("--year", help="要處理的年份（例如 2023），或 all 代表全部年份依序分年。"
                                  "未指定時只列出可用年份，不會處理")
    p.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD,
                   help=f"imagehash 漢明距離門檻（預設 {DEFAULT_THRESHOLD}）")
    p.add_argument("--no-geocode", action="store_true", help="停用線上地點查詢（只用快取，否則為未知地點）")
    p.add_argument("--execute", action="store_true", help="產生計畫後實際執行（預設只預覽）")
    p.add_argument("--scan-years", action="store_true", help="只列出可用年份")
    p.add_argument("--save-plan", metavar="檔案", help="將計畫另存為文字檔（.txt）")
    p.add_argument("--rename-files", dest="rename_files", action="store_true", default=False,
                   help="同時將保留的照片重新命名為 YYYYMMDD_HHMMSS.ext（命令列預設不重新命名照片）")
    p.add_argument("--no-rename-files", dest="rename_files", action="store_false",
                   help="不要重新命名照片（命令列預設）")
    p.add_argument("--gui", action="store_true", help="開啟圖形介面")
    return p


def run_cli(args) -> int:
    if not args.root:
        print("請以 --root 指定照片根目錄。", file=sys.stderr)
        return 2
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(f"找不到資料夾：{root}", file=sys.stderr)
        return 2

    def progress(stage, i, total):
        pass

    photos = scan_photos(root, progress)
    years = scan_years(root, photos)
    if args.scan_years or args.year is None:
        print(f"根目錄：{root}")
        print(f"照片數量：{len(photos)}")
        print("可用年份：" + ("、".join(str(y) for y in years) if years else "（沒有找到照片）"))
        if not args.scan_years:
            print("請以 --year 指定要處理的年份（分年處理），或 --year all 依序處理全部年份。")
        if args.execute:
            print("未指定年份，不會執行任何變更。")
            return 2
        return 0

    try:
        year_sel = parse_year_arg(args.year)
    except argparse.ArgumentTypeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    plan = build_plan(root, years=year_sel, threshold=args.threshold, geocode=not args.no_geocode, photos=photos,
                      rename_files=bool(getattr(args, "rename_files", False)))
    text = format_plan(plan)
    print(text)
    if args.save_plan:
        Path(args.save_plan).write_text(text + "\n", encoding="utf-8")
        print(f"計畫已儲存：{args.save_plan}")

    if args.execute:
        result = execute_plan(plan)
        print(format_execution_result(result))
        return 1 if result.errors else 0
    return 0


# ---------------------------------------------------------------------------
# 圖形介面
# ---------------------------------------------------------------------------
class PhotoOrganizerApp:
    """Tkinter 圖形介面。耗時工作在背景執行緒執行，透過 queue 回到主執行緒更新畫面。"""

    def __init__(self, master):
        import tkinter as tk
        from tkinter import ttk, scrolledtext

        self.tk = tk
        self.ttk = ttk
        self.master = master
        master.title(APP_NAME)
        master.geometry("1080x900")
        master.minsize(820, 600)

        self.root_var = tk.StringVar()
        self.year_var = tk.StringVar()
        self.threshold_var = tk.IntVar(value=DEFAULT_THRESHOLD)
        self.geocode_var = tk.BooleanVar(value=True)
        self.rename_files_var = tk.BooleanVar(value=True)  # 預設同時重新命名照片
        self.status_var = tk.StringVar(value="請選擇照片根目錄，然後按「掃描年份」。")

        self.plan: Optional[Plan] = None
        self.plan_text: str = ""
        self.plan_signature = None
        self.busy = False
        self.cancel_event = threading.Event()
        import queue

        self.queue = queue.Queue()

        self._build_ui(scrolledtext)
        self._poll_queue()

        # 設定變更時，先前的計畫即失效
        for var in (self.root_var, self.year_var, self.threshold_var, self.geocode_var, self.rename_files_var):
            var.trace_add("write", lambda *_: self._invalidate_plan())

    # ----- 配色（溫暖、繽紛的相簿風格） -----
    COLORS = {
        "bg": "#FFF8F1",          # 暖奶油底色
        "card": "#FFFFFF",        # 卡片白
        "border": "#F1E4D3",      # 卡片柔和邊框
        "header": "#FF6B6B",      # 珊瑚／夕陽色標題列
        "header2": "#FF8E53",     # 標題列漸層尾端
        "text": "#3F3A36",        # 主要文字
        "muted": "#8A7F76",       # 次要說明文字
        "indigo": "#6366F1",
        "indigo_hover": "#4F46E5",
        "sky": "#3B82F6",
        "sky_hover": "#2563EB",
        "teal": "#0D9488",
        "teal_hover": "#0F766E",
        "green": "#16A34A",
        "green_hover": "#15803D",
        "amber": "#F59E0B",
        "amber_hover": "#D97706",
        "coral": "#EF4444",
        "coral_hover": "#DC2626",
        "disabled": "#CBD5E1",
        "disabled_fg": "#64748B",
        "trough": "#E2E8F0",
        "output_bg": "#FFFEFC",
    }

    def _pick_font_family(self):
        """挑選支援中文的字型；找不到時使用系統預設。"""
        try:
            from tkinter import font as tkfont

            families = set(tkfont.families(self.master))
        except Exception:
            return None
        for name in ("Noto Sans CJK TC", "Noto Sans TC", "PingFang TC", "Microsoft JhengHei",
                     "Microsoft YaHei", "Noto Sans CJK SC", "WenQuanYi Micro Hei"):
            if name in families:
                return name
        return None

    def _apply_theme(self):
        """套用 clam 主題與自訂配色（clam 在 macOS / Windows / Linux 都能顯示自訂按鈕顏色）。"""
        ttk = self.ttk
        c = self.COLORS
        style = ttk.Style(self.master)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        self.style = style
        fam = self._pick_font_family()
        self.font_family = fam
        base = (fam, 10) if fam else ("TkDefaultFont", 10)
        bold = (fam, 10, "bold") if fam else ("TkDefaultFont", 10, "bold")
        self.master.configure(bg=c["bg"])

        style.configure(".", background=c["bg"], foreground=c["text"], font=base)
        style.configure("TFrame", background=c["bg"])
        style.configure("TLabel", background=c["bg"], foreground=c["text"], font=base)
        style.configure("Muted.TLabel", background=c["card"], foreground=c["muted"])
        style.configure("CardLabel.TLabel", background=c["card"], foreground=c["text"])
        style.configure("Status.TLabel", background=c["bg"], foreground=c["teal_hover"], font=bold)

        # 卡片面板
        style.configure("Card.TFrame", background=c["card"], bordercolor=c["border"],
                        lightcolor=c["border"], darkcolor=c["border"], relief="solid", borderwidth=1)
        style.configure("Card.TLabelframe", background=c["card"], bordercolor=c["border"],
                        lightcolor=c["border"], darkcolor=c["border"], relief="solid", borderwidth=1)
        style.configure("Card.TLabelframe.Label", background=c["card"], foreground=c["teal_hover"], font=bold)
        style.configure("CardInner.TFrame", background=c["card"])

        # 輸入元件
        style.configure("TEntry", fieldbackground="#FFFDFB", bordercolor=c["border"], lightcolor=c["border"],
                        darkcolor=c["border"], insertcolor=c["text"], padding=4)
        style.map("TEntry", bordercolor=[("focus", c["teal"])])
        style.configure("TCombobox", fieldbackground="#FFFDFB", background="#EEF2FF", bordercolor=c["border"],
                        arrowcolor=c["indigo"], padding=3)
        style.map("TCombobox", fieldbackground=[("readonly", "#FFFDFB")],
                  selectbackground=[("readonly", "#FFFDFB")], selectforeground=[("readonly", c["text"])],
                  bordercolor=[("focus", c["indigo"])])
        style.configure("TSpinbox", fieldbackground="#FFFDFB", background="#EEF2FF", bordercolor=c["border"],
                        arrowcolor=c["indigo"], padding=2)
        style.configure("Card.TCheckbutton", background=c["card"], foreground=c["text"],
                        indicatorbackground="#FFFFFF", indicatorforeground="#FFFFFF", focuscolor=c["card"])
        style.map("Card.TCheckbutton",
                  indicatorbackground=[("selected", c["teal"]), ("active", "#F0FDFA")],
                  background=[("active", c["card"])])
        style.configure("Card.Horizontal.TScale", background=c["teal"], troughcolor="#FDE7D6",
                        bordercolor=c["border"], lightcolor=c["teal"], darkcolor=c["teal"])

        # 按鈕
        def button(name, bg, hover, fg="white", font=bold, disabled_bg=None):
            style.configure(name, background=bg, foreground=fg, font=font, padding=(12, 6),
                            borderwidth=0, focusthickness=0, relief="flat", anchor="center")
            maps_bg = [("disabled", disabled_bg or bg), ("pressed", hover), ("active", hover)]
            maps_fg = [("disabled", c["disabled_fg"] if disabled_bg else fg)]
            style.map(name, background=maps_bg, foreground=maps_fg)

        button("Sky.TButton", c["sky"], c["sky_hover"])
        button("Indigo.TButton", c["indigo"], c["indigo_hover"])
        button("Teal.TButton", c["teal"], c["teal_hover"])
        button("Green.TButton", c["green"], c["green_hover"], disabled_bg=c["disabled"])
        button("Amber.TButton", c["amber"], c["amber_hover"], disabled_bg=c["disabled"])
        button("Coral.TButton", c["coral"], c["coral_hover"], disabled_bg=c["disabled"])

        # 進度條
        style.configure("Warm.Horizontal.TProgressbar", troughcolor=c["trough"], background=c["teal"],
                        bordercolor=c["trough"], lightcolor=c["teal"], darkcolor=c["teal"], thickness=14)

    def _build_header(self, parent):
        """頂部標題橫幅：珊瑚到橙色的漸層，加上白色標題與副標題。"""
        tk = self.tk
        c = self.COLORS
        fam = self.font_family
        canvas = tk.Canvas(parent, height=78, highlightthickness=0, bd=0, bg=c["header"])
        canvas.grid(row=0, column=0, sticky="ew")

        def draw(_event=None):
            canvas.delete("all")
            w = max(canvas.winfo_width(), 1)
            h = 78
            start = (255, 107, 107)   # #FF6B6B
            end = (255, 160, 82)      # 暖橙
            steps = max(w // 4, 1)
            for i in range(steps):
                t = i / max(steps - 1, 1)
                col = "#%02x%02x%02x" % tuple(int(start[k] + (end[k] - start[k]) * t) for k in range(3))
                canvas.create_rectangle(i * 4, 0, (i + 1) * 4 + 1, h, fill=col, outline=col)
            # 裝飾圓點，營造活潑感
            for (cx, cy, r, col) in ((w - 60, 22, 26, "#FFD166"), (w - 120, 58, 14, "#FFE8A3"),
                                     (w - 30, 62, 10, "#FFF1F1"), (w - 170, 18, 8, "#FFFFFF")):
                canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col, outline=col)
            title_font = (fam, 20, "bold") if fam else ("TkDefaultFont", 20, "bold")
            sub_font = (fam, 11) if fam else ("TkDefaultFont", 11)
            canvas.create_text(24, 28, anchor="w", text="照片整理助手", fill="white", font=title_font)
            canvas.create_text(26, 56, anchor="w", text="依 EXIF 日期與地點分類，輕鬆挑出重複照片",
                               fill="#FFF7ED", font=sub_font)

        canvas.bind("<Configure>", draw)
        self.header_canvas = canvas

    # ----- 介面配置 -----
    def _build_ui(self, scrolledtext):
        tk, ttk = self.tk, self.ttk
        self._apply_theme()
        c = self.COLORS
        pad = {"padx": 6, "pady": 5}

        outer = ttk.Frame(self.master)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        self._build_header(outer)

        frm = ttk.Frame(outer, padding=10)
        frm.grid(row=1, column=0, sticky="nsew")
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(4, weight=1)

        # 根目錄（卡片）
        folder_card = ttk.Frame(frm, style="Card.TFrame", padding=10)
        folder_card.grid(row=0, column=0, sticky="ew", **pad)
        folder_card.columnconfigure(1, weight=1)
        ttk.Label(folder_card, text="照片根目錄：", style="CardLabel.TLabel").grid(row=0, column=0, sticky="w", padx=4)
        self.entry_root = ttk.Entry(folder_card, textvariable=self.root_var)
        self.entry_root.grid(row=0, column=1, sticky="ew", padx=6)
        btns = ttk.Frame(folder_card, style="CardInner.TFrame")
        btns.grid(row=0, column=2, sticky="e", padx=4)
        self.btn_browse = ttk.Button(btns, text="瀏覽…", command=self.on_browse, style="Sky.TButton")
        self.btn_browse.pack(side="left", padx=3)
        self.btn_scan = ttk.Button(btns, text="掃描年份", command=self.on_scan_years, style="Indigo.TButton")
        self.btn_scan.pack(side="left", padx=3)

        # 年份與選項（卡片）
        opt = ttk.LabelFrame(frm, text=" 選項 ", style="Card.TLabelframe", padding=10)
        opt.grid(row=1, column=0, sticky="ew", **pad)
        ttk.Label(opt, text="分年選擇：", style="CardLabel.TLabel").grid(row=0, column=0, sticky="w", padx=4)
        self.combo_year = ttk.Combobox(opt, textvariable=self.year_var, state="readonly", width=24, values=[])
        self.combo_year.grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(opt, text="相似門檻（漢明距離）：", style="CardLabel.TLabel").grid(row=0, column=2, sticky="w", padx=(16, 4))
        self.scale_threshold = ttk.Scale(opt, from_=0, to=20, orient="horizontal", length=160,
                                         command=self._on_scale, style="Card.Horizontal.TScale")
        self.scale_threshold.set(DEFAULT_THRESHOLD)
        self.scale_threshold.grid(row=0, column=3, sticky="w", padx=4)
        self.spin_threshold = ttk.Spinbox(opt, from_=0, to=64, width=5, textvariable=self.threshold_var,
                                          command=self._on_spin)
        self.spin_threshold.grid(row=0, column=4, sticky="w", padx=4)
        self.chk_geocode = ttk.Checkbutton(opt, text="線上查詢地點（Nominatim 繁體中文）", variable=self.geocode_var,
                                           style="Card.TCheckbutton")
        self.chk_geocode.grid(row=1, column=0, columnspan=3, sticky="w", padx=4, pady=(8, 0))
        ttk.Label(opt, text="（取消勾選＝離線模式：只用快取，否則標為「未知地點」）", style="Muted.TLabel").grid(
            row=1, column=3, columnspan=2, sticky="w", pady=(8, 0))
        self.chk_rename_files = ttk.Checkbutton(opt, text="同時重新命名照片（YYYYMMDD_HHMMSS）",
                                                variable=self.rename_files_var, style="Card.TCheckbutton")
        self.chk_rename_files.grid(row=2, column=0, columnspan=3, sticky="w", padx=4, pady=(6, 0))
        ttk.Label(opt, text="（同一秒的連拍會加上 _01、_02；移到「待刪」的重複照片保留原檔名）", style="Muted.TLabel").grid(
            row=2, column=3, columnspan=2, sticky="w", pady=(6, 0))

        # 動作按鈕（卡片）
        act = ttk.Frame(frm, style="Card.TFrame", padding=8)
        act.grid(row=2, column=0, sticky="ew", **pad)
        self.btn_plan = ttk.Button(act, text="產生整理計畫（預覽，不執行）", command=self.on_generate_plan,
                                   style="Teal.TButton")
        self.btn_plan.pack(side="left", padx=5)
        self.btn_execute = ttk.Button(act, text="確認並執行計畫", command=self.on_execute, state="disabled",
                                      style="Green.TButton")
        self.btn_execute.pack(side="left", padx=5)
        self.btn_export = ttk.Button(act, text="匯出計畫 (.txt)", command=self.on_export, state="disabled",
                                     style="Amber.TButton")
        self.btn_export.pack(side="left", padx=5)
        self.btn_cancel = ttk.Button(act, text="取消", command=self.on_cancel, state="disabled",
                                     style="Coral.TButton")
        self.btn_cancel.pack(side="left", padx=5)

        # 進度與狀態
        prog = ttk.Frame(frm)
        prog.grid(row=3, column=0, sticky="ew", padx=6, pady=(4, 0))
        prog.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=100, style="Warm.Horizontal.TProgressbar")
        self.progress.grid(row=0, column=0, sticky="ew", padx=4)
        ttk.Label(prog, textvariable=self.status_var, style="Status.TLabel").grid(
            row=1, column=0, sticky="w", padx=6, pady=(4, 0))

        # 預覽計畫（卡片）
        out_card = ttk.LabelFrame(frm, text=" 預覽計畫 ", style="Card.TLabelframe", padding=8)
        out_card.grid(row=4, column=0, sticky="nsew", **pad)
        out_card.columnconfigure(0, weight=1)
        out_card.rowconfigure(0, weight=1)
        mono = "Noto Sans Mono CJK TC"
        try:
            from tkinter import font as tkfont

            if mono not in set(tkfont.families(self.master)):
                mono = "TkFixedFont"
        except Exception:
            mono = "TkFixedFont"
        self.output = scrolledtext.ScrolledText(out_card, wrap="none", font=(mono, 10),
                                                background=c["output_bg"], foreground=c["text"],
                                                insertbackground=c["text"], relief="flat", borderwidth=0,
                                                padx=12, pady=10, spacing1=1, spacing3=1)
        self.output.grid(row=0, column=0, sticky="nsew")
        self.output.configure(state="disabled")
        self._configure_output_tags()

    def _configure_output_tags(self):
        """設定預覽計畫的彩色標籤。"""
        fam = self.font_family
        bold = (fam, 10, "bold") if fam else ("TkFixedFont", 10, "bold")
        o = self.output
        o.tag_config("divider", foreground="#64748B")
        o.tag_config("year", foreground="#0F766E", background="#ECFDF5", font=bold)
        o.tag_config("section", foreground="#4338CA", font=bold)
        o.tag_config("folder_rename", foreground="#1D4ED8")
        o.tag_config("move", foreground="#DC2626")
        o.tag_config("photo_rename", foreground="#047857")
        o.tag_config("note", foreground="#B45309")
        o.tag_config("unchanged", foreground="#64748B")
        o.tag_config("total", foreground="#9A3412", font=bold)
        o.tag_config("done", foreground="#15803D")

    @staticmethod
    def _tag_for_line(line: str, section: str) -> tuple:
        """依行內容決定標籤，並回傳更新後的區段狀態。"""
        stripped = line.strip()
        if not stripped:
            return None, section
        if set(stripped) <= {"="} or set(stripped) <= {"-"}:
            return "divider", section
        if stripped.startswith("【") and "年】" in stripped:
            return "year", section
        if stripped.startswith(("一、", "二、", "三、")):
            if stripped.startswith("一、"):
                section = "folder"
            elif stripped.startswith("二、"):
                section = "dup"
            else:
                section = "photo"
            return "section", section
        if stripped.startswith("注意事項") or stripped.startswith("執行結果"):
            section = "other"
            return "section", section
        if "[移動]" in stripped or stripped.startswith("[已移動]"):
            return "move", section
        if stripped.startswith("[已重新命名照片]"):
            return "photo_rename", section
        if "[重新命名]" in stripped or stripped.startswith("[已重新命名]"):
            return ("photo_rename" if section == "photo" else "folder_rename"), section
        if stripped.startswith("[不變更]"):
            return "unchanged", section
        if stripped.startswith("!") or "※" in stripped:
            return "note", section
        if stripped.startswith(("小計", "總計", "完成：")):
            return "total", section
        if stripped.startswith("重複群組"):
            return "move", section
        return None, section

    def _insert_colored(self, text: str):
        """逐行插入文字並套用顏色標籤（不改變文字內容本身）。"""
        section = ""
        lines = text.split("\n")
        for i, line in enumerate(lines):
            tag, section = self._tag_for_line(line, section)
            chunk = line + ("\n" if i < len(lines) - 1 else "")
            if tag:
                self.output.insert("end", chunk, (tag,))
            else:
                self.output.insert("end", chunk)

    # ----- 小工具 -----
    def _on_scale(self, value):
        try:
            v = int(round(float(value)))
            if v != self.threshold_var.get():
                self.threshold_var.set(v)
        except Exception:
            pass

    def _on_spin(self):
        try:
            self.scale_threshold.set(self.threshold_var.get())
        except Exception:
            pass

    def _set_output(self, text: str):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self._insert_colored(text)
        self.output.configure(state="disabled")

    def _append_output(self, text: str):
        self.output.configure(state="normal")
        self._insert_colored(text + "\n")
        self.output.see("end")
        self.output.configure(state="disabled")

    def _signature(self):
        try:
            th = int(self.threshold_var.get())
        except Exception:
            th = DEFAULT_THRESHOLD
        return (self.root_var.get().strip(), self.year_var.get(), th, bool(self.geocode_var.get()),
                bool(self.rename_files_var.get()))

    def _invalidate_plan(self):
        if self.plan is not None and self._signature() != self.plan_signature:
            self.plan = None
            self.btn_execute.configure(state="disabled")
            self.status_var.set("設定已變更，請重新產生整理計畫。")

    def _set_busy(self, busy: bool):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_browse, self.btn_scan, self.btn_plan):
            b.configure(state=state)
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        if busy:
            self.btn_execute.configure(state="disabled")
        else:
            self.btn_execute.configure(state="normal" if self.plan is not None else "disabled")
        self.btn_export.configure(state="normal" if (not busy and self.plan_text) else "disabled")

    def _get_root(self) -> Optional[Path]:
        from tkinter import messagebox

        text = self.root_var.get().strip()
        if not text:
            messagebox.showwarning(APP_NAME, "請先選擇照片根目錄。")
            return None
        root = Path(text).expanduser()
        if not root.is_dir():
            messagebox.showerror(APP_NAME, f"找不到資料夾：\n{root}")
            return None
        return root.resolve()

    def _selected_years(self):
        label = self.year_var.get()
        if not label:
            return "unset"
        if label == ALL_YEARS_LABEL:
            return None
        try:
            return [int(label)]
        except ValueError:
            return "unset"

    # ----- 背景工作 -----
    def _run_in_thread(self, work: Callable, on_done: Callable):
        self.cancel_event.clear()
        self._set_busy(True)
        self.progress.configure(value=0)

        def progress(stage, i, total):
            self.queue.put(("progress", stage, i, total))

        def runner():
            try:
                result = work(progress)
                self.queue.put(("done", on_done, result))
            except InterruptedError:
                self.queue.put(("cancelled",))
            except Exception as exc:
                self.queue.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=runner, daemon=True).start()

    def _poll_queue(self):
        import queue as _q
        from tkinter import messagebox

        try:
            while True:
                msg = self.queue.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    _, stage, i, total = msg
                    pct = (i / total * 100) if total else 0
                    self.progress.configure(value=pct)
                    self.status_var.set(f"{stage}… {i}/{total}")
                elif kind == "done":
                    _, cb, result = msg
                    self._set_busy(False)
                    self.progress.configure(value=100)
                    cb(result)
                elif kind == "cancelled":
                    self._set_busy(False)
                    self.status_var.set("已取消。")
                elif kind == "error":
                    self._set_busy(False)
                    self.status_var.set("發生錯誤。")
                    messagebox.showerror(APP_NAME, f"發生錯誤：\n{msg[1]}")
        except _q.Empty:
            pass
        self.master.after(100, self._poll_queue)

    # ----- 事件 -----
    def on_browse(self):
        from tkinter import filedialog

        path = filedialog.askdirectory(title="選擇照片根目錄")
        if path:
            self.root_var.set(path)
            self.on_scan_years()

    def on_scan_years(self):
        root = self._get_root()
        if root is None:
            return

        def work(progress):
            photos = scan_photos(root, progress, self.cancel_event)
            return photos, scan_years(root, photos)

        def done(result):
            photos, years = result
            values = [str(y) for y in years]
            if years:
                values.append(ALL_YEARS_LABEL)
            self.combo_year.configure(values=values)
            # 預設選擇最新的單一年份，而不是全部年份
            self.year_var.set(str(years[-1]) if years else "")
            self.status_var.set(
                f"掃描完成：{len(photos)} 張照片，可用年份：{'、'.join(str(y) for y in years) or '無'}。"
                "請選擇年份後按「產生整理計畫（預覽，不執行）」。"
            )

        self.status_var.set("掃描中…")
        self._run_in_thread(work, done)

    def on_generate_plan(self):
        from tkinter import messagebox

        root = self._get_root()
        if root is None:
            return
        years = self._selected_years()
        if years == "unset":
            messagebox.showwarning(APP_NAME, "請先按「掃描年份」，並選擇要處理的年份。")
            return
        try:
            threshold = int(self.threshold_var.get())
        except Exception:
            threshold = DEFAULT_THRESHOLD
        geocode = bool(self.geocode_var.get())
        rename_files = bool(self.rename_files_var.get())
        signature = self._signature()

        def work(progress):
            plan = build_plan(root, years=years, threshold=threshold, geocode=geocode,
                              progress=progress, cancel=self.cancel_event, rename_files=rename_files)
            return plan, format_plan(plan)

        def done(result):
            plan, text = result
            self.plan = plan
            self.plan_text = text
            self.plan_signature = signature
            self._set_output(text)
            self.btn_execute.configure(state="normal")
            self.btn_export.configure(state="normal")
            self.status_var.set(
                f"計畫已產生（預覽，未修改任何檔案）：重新命名 {len(plan.renames)} 個資料夾，"
                f"移動 {len(plan.moves)} 張重複照片"
                + (f"，重新命名 {len(plan.file_renames)} 張照片" if plan.rename_files else "")
                + "。確認後可按「確認並執行計畫」。"
            )

        self.plan = None
        self.status_var.set("產生計畫中…")
        self._run_in_thread(work, done)

    def on_execute(self):
        from tkinter import messagebox

        if self.plan is None:
            messagebox.showwarning(APP_NAME, "請先產生整理計畫。")
            return
        if self._signature() != self.plan_signature:
            self._invalidate_plan()
            messagebox.showwarning(APP_NAME, "設定已變更，請重新產生整理計畫。")
            return
        plan = self.plan
        ok = messagebox.askyesno(
            APP_NAME,
            f"即將執行 {plan.year_label} 的整理計畫：\n\n"
            f"・重新命名 {len(plan.renames)} 個資料夾\n"
            f"・移動 {len(plan.moves)} 張重複照片到「{PENDING_DIR_NAME}」\n"
            + (f"・重新命名 {len(plan.file_renames)} 張照片（YYYYMMDD_HHMMSS）\n" if plan.rename_files else "")
            + "\n"
            "建議先用「匯出計畫 (.txt)」保存計畫。確定要執行嗎？",
            icon="warning",
        )
        if not ok:
            self.status_var.set("已取消執行，沒有修改任何檔案。")
            return

        def work(progress):
            return execute_plan(plan, progress)

        def done(result):
            self._append_output(format_execution_result(result))
            self.plan = None  # 執行後計畫失效，需重新產生
            self.btn_execute.configure(state="disabled")
            self.status_var.set(
                f"執行完成：重新命名 {result.renamed} 個資料夾，移動 {result.moved} 張照片。"
                + (f"有 {len(result.errors)} 個錯誤。" if result.errors else "")
            )

        self.status_var.set("執行中…")
        self._run_in_thread(work, done)

    def on_export(self):
        from tkinter import filedialog, messagebox

        if not self.plan_text:
            return
        default = f"照片整理計畫_{datetime.now():%Y%m%d_%H%M%S}.txt"
        path = filedialog.asksaveasfilename(title="匯出計畫", defaultextension=".txt", initialfile=default,
                                            filetypes=[("文字檔", "*.txt"), ("所有檔案", "*.*")])
        if path:
            try:
                Path(path).write_text(self.plan_text + "\n", encoding="utf-8")
                self.status_var.set(f"計畫已匯出：{path}")
            except Exception as exc:
                messagebox.showerror(APP_NAME, f"匯出失敗：{exc}")

    def on_cancel(self):
        self.cancel_event.set()
        self.status_var.set("取消中…")


def launch_gui() -> int:
    try:
        import tkinter as tk
    except ImportError:
        print("此 Python 沒有 Tkinter，請安裝 python3-tk（Windows/macOS 官方安裝程式已內含），或改用命令列參數。",
              file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"無法開啟圖形介面（{exc}），請改用命令列參數，例如 --root <資料夾> --year 2023。", file=sys.stderr)
        return 2
    PhotoOrganizerApp(root)
    root.mainloop()
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.gui or (argv is None and len(sys.argv) == 1) or (argv is not None and len(argv) == 0):
        return launch_gui()
    if args.root is None:
        parser.print_help()
        return 2
    return run_cli(args)


if __name__ == "__main__":
    sys.exit(main())
