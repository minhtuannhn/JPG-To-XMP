import base64
import hashlib
import io
import math
import os
import re
import shutil
import struct
import subprocess
import uuid
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from PySide6.QtCore import Qt, QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QFont, QPixmap, QImage
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFrame, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QCheckBox, QTreeWidget, QTreeWidgetItem,
    QTextEdit, QSplitter, QTabWidget, QFileDialog, QMessageBox, QHeaderView,
    QSizePolicy, QStackedWidget, QGridLayout, QScrollArea, QSlider, QComboBox
)

NS = {
    "x": "adobe:ns:meta/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "crs": "http://ns.adobe.com/camera-raw-settings/1.0/",
}

EXCLUDE_CRS_KEYS = {
    "RawFileName",
    "MaskGroupBasedCorrections",
    "RetouchAreas",
    "CropTop",
    "CropLeft",
    "CropBottom",
    "CropRight",
    "CropAngle",
    "CropWidth",
    "CropHeight",
    "CropUnits",
    "AlreadyApplied",
}

SIGNED_INT_SLIDERS = {
    "Tint", "Contrast2012", "Highlights2012", "Shadows2012",
    "Whites2012", "Blacks2012", "Texture", "Clarity2012",
    "Dehaze", "Vibrance", "Saturation",
    "ParametricShadows", "ParametricDarks", "ParametricLights", "ParametricHighlights",
    "ShadowTint", "RedHue", "RedSaturation", "GreenHue", "GreenSaturation",
    "BlueHue", "BlueSaturation",
    "ColorGradeShadowLum", "ColorGradeMidtoneLum", "ColorGradeHighlightLum", "ColorGradeGlobalLum",
    "VignetteAmount", "PostCropVignetteAmount",
}

SIGNED_INT_PREFIXES = (
    "HueAdjustment", "SaturationAdjustment", "LuminanceAdjustment",
)

HUE_WHEEL_KEYS = {
    "SplitToningShadowHue", "SplitToningHighlightHue",
    "ColorGradeShadowHue", "ColorGradeMidtoneHue",
    "ColorGradeHighlightHue", "ColorGradeGlobalHue",
}

ZERO_ON_INVERT_KEYS = {
    "Sharpness", "LuminanceSmoothing", "ColorNoiseReduction",
    "GrainAmount", "DefringePurpleAmount", "DefringeGreenAmount",
}

PREFIX_MAP = {
    "wb_light": (
        "WhiteBalance", "Temperature", "ColorTemperature", "Tint", "Exposure", "Contrast",
        "Highlights", "Shadows", "Whites", "Blacks", "Texture",
        "Clarity", "Dehaze", "Vibrance", "Saturation", "Parametric",
    ),
    "curve": ("ToneCurve", "CurveRefineSaturation"),
    "hsl": (
        "HueAdjustment", "SaturationAdjustment", "LuminanceAdjustment",
        "SplitToning", "ColorGrade", "PointColors", "ColorVariance",
        "ShadowTint", "RedHue", "RedSaturation", "GreenHue",
        "GreenSaturation", "BlueHue", "BlueSaturation",
    ),
    "detail": ("Sharpness", "Sharpen", "Luminance", "ColorNoise", "Defringe"),
    "optics": ("Vignette", "PostCropVignette", "Grain"),
}


def find_exiftool() -> str | None:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "exiftool.exe",
        Path.cwd() / "exiftool.exe",
        Path(r"C:\Windows\exiftool.exe"),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        p = Path(directory) / "exiftool.exe"
        if p.exists():
            return str(p)
    return None


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name.strip())
    return cleaned or "Custom_Preset"


def default_lr_settings_dir() -> Path:
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return Path(appdata) / "Adobe" / "CameraRaw" / "Settings"
    return Path.home() / "AppData" / "Roaming" / "Adobe" / "CameraRaw" / "Settings"


def default_lr_modules_dir() -> Path:
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return Path(appdata) / "Adobe" / "Lightroom" / "Modules"
    return Path.home() / "AppData" / "Roaming" / "Adobe" / "Lightroom" / "Modules"


def find_lightroom_exe() -> str | None:
    candidates = [
        Path(r"C:\Program Files\Adobe\Adobe Lightroom Classic\Lightroom.exe"),
        Path(r"C:\Program Files\Adobe\Adobe Lightroom\Lightroom.exe"),
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        p = Path(directory) / "Lightroom.exe"
        if p.exists():
            return str(p)
    return None


def ensure_lr_sync_plugin() -> Path:
    src = Path(__file__).resolve().parent / "ExifXmpSync.lrplugin"
    dst = default_lr_modules_dir() / "ExifXmpSync.lrplugin"
    if not src.exists():
        raise RuntimeError(f"Không tìm thấy thư mục plugin: {src}")
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.is_file() and item.name != "pending_apply.lua":
            shutil.copy2(item, dst / item.name)
    return dst


def _to_lua_scalar(val: str) -> str:
    s = val.strip()
    if s in {"True", "true"}:
        return "true"
    if s in {"False", "false"}:
        return "false"
    try:
        if "." in s:
            return str(float(s))
        return str(int(s))
    except ValueError:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'


def build_lua_develop_settings(
    raw_xmp: str,
    preset_name: str,
    enabled_groups: set[str],
    include_look: bool,
    invert: bool = False,
) -> tuple[str, int]:
    root = ET.fromstring(raw_xmp)
    rdf_elem = root.find(".//rdf:RDF", NS)
    descs = rdf_elem.findall("rdf:Description", NS) if rdf_elem is not None else root.findall(".//rdf:Description", NS)
    if not descs:
        raise ValueError("Không đọc được rdf:Description trong XMP.")

    allowed_prefixes = set()
    for g in enabled_groups:
        allowed_prefixes.update(PREFIX_MAP.get(g, ()))

    skip_keys = EXCLUDE_CRS_KEYS | {"Version", "CompatibleVersion", "ProcessVersion", "HasSettings"}
    lines: list[str] = []
    count = 0

    for desc in descs:
        for k_full, v in desc.attrib.items():
            if not k_full.startswith(f"{{{NS['crs']}}}"):
                continue
            k = local_name(k_full)
            if k in skip_keys:
                continue
            if include_look and not invert and k == "CameraProfile":
                lines.append(f"        {k} = {_to_lua_scalar(v)},")
                count += 1
            elif k.startswith(tuple(allowed_prefixes)):
                out_val: str | None = invert_crs_value(k, v) if invert else v
                if out_val is None:
                    continue
                lines.append(f"        {k} = {_to_lua_scalar(out_val)},")
                count += 1

        for child in list(desc):
            if not child.tag.startswith(f"{{{NS['crs']}}}"):
                continue
            k = local_name(child.tag)
            if k in skip_keys or k == "Look":
                continue
            if not k.startswith(tuple(allowed_prefixes)):
                continue
            if k.startswith("ToneCurvePV2012"):
                curve_elem = invert_tone_curve_element(child) if invert else child
                pts: list[str] = []
                for li in curve_elem.findall(".//rdf:li", NS):
                    if li.text and "," in li.text:
                        x_str, y_str = li.text.split(",", 1)
                        try:
                            pts.append(str(int(round(float(x_str.strip())))))
                            pts.append(str(int(round(float(y_str.strip())))))
                        except ValueError:
                            continue
                if pts:
                    lines.append(f"        {k} = {{ {', '.join(pts)} }},")
                    count += 1
            elif child.text and child.text.strip():
                raw_text = child.text.strip()
                out_val = invert_crs_value(k, raw_text) if invert else raw_text
                if out_val is None:
                    continue
                lines.append(f"        {k} = {_to_lua_scalar(out_val)},")
                count += 1

    if count == 0:
        raise ValueError("Không có thông số crs:* nào để gửi sang Lightroom.")

    safe_name = preset_name.replace("\\", "\\\\").replace('"', '\\"')
    lua_body = "\n".join(lines)
    return f'return {{\n    name = "{safe_name}",\n    settings = {{\n{lua_body}\n    }},\n}}\n', count


def inspect_metadata_summary(image_path: Path, exiftool_bin: str) -> str:
    if not exiftool_bin:
        return "Chưa có exiftool.exe."
    proc = subprocess.run(
        [
            exiftool_bin,
            "-s", "-s", "-s",
            "-Make", "-Model", "-LensModel", "-ISO", "-ShutterSpeed", "-Aperture",
            str(image_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return " | ".join(lines) if lines else "Không đọc được EXIF cơ bản."


def extract_xmp_raw(image_path: Path | None, exiftool_bin: str) -> str:
    if image_path is None or not image_path.exists():
        raise RuntimeError("Vui lòng chọn ảnh hoặc file .xmp trước.")

    if image_path.suffix.lower() == ".xmp":
        return image_path.read_text(encoding="utf-8", errors="replace")

    if not exiftool_bin:
        raise RuntimeError("Không tìm thấy exiftool.exe. Hãy đặt cạnh file .py hoặc trong PATH.")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [exiftool_bin, "-b", "-xmp", str(image_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    text = proc.stdout.strip()
    start = text.find("<x:xmpmeta")
    end = text.rfind("</x:xmpmeta>")
    if start != -1 and end != -1:
        return text[start : end + len("</x:xmpmeta>")]

    rdf_s = text.find("<rdf:RDF")
    rdf_e = text.rfind("</rdf:RDF>")
    if rdf_s != -1 and rdf_e != -1:
        return f'<x:xmpmeta xmlns:x="adobe:ns:meta/">{text[rdf_s : rdf_e + len("</rdf:RDF>")]}</x:xmpmeta>'

    exif_info = inspect_metadata_summary(image_path, exiftool_bin)
    raise RuntimeError(
        f"Ảnh không chứa gói XMP/CRS chỉnh màu (EXIF hiện có: {exif_info}). "
        "Hãy dùng file ảnh có nhúng XMP hoặc file .XMP gốc."
    )


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def invert_crs_value(key: str, val: str) -> str | None:
    s = val.strip()
    if key == "Exposure2012":
        try:
            num = max(-5.0, min(5.0, -float(s)))
            return "0" if abs(num) < 1e-6 else f"{num:+.2f}"
        except ValueError:
            return s

    if key in {"Temperature", "ColorTemperature"}:
        try:
            num = int(round(float(s)))
        except ValueError:
            return None
        if -100 <= num <= 100:
            inv = -num
            return "0" if inv == 0 else f"{inv:+d}"
        return None

    if key == "WhiteBalance":
        return "As Shot"

    if key == "ToneCurveName2012":
        return "Custom"

    if key in SIGNED_INT_SLIDERS or key.startswith(SIGNED_INT_PREFIXES):
        try:
            inv = -int(round(float(s)))
            return "0" if inv == 0 else f"{inv:+d}"
        except ValueError:
            return s

    if key in HUE_WHEEL_KEYS:
        try:
            return str((int(round(float(s))) + 180) % 360)
        except ValueError:
            return s

    if key in ZERO_ON_INVERT_KEYS:
        return "0"

    return s


def invert_tone_curve_element(elem: ET.Element) -> ET.Element:
    cloned = ET.fromstring(ET.tostring(elem, encoding="unicode"))
    seq = cloned.find(".//rdf:Seq", NS)
    if seq is None:
        return cloned

    points: list[tuple[int, int]] = []
    for li in list(seq):
        if li.text and "," in li.text:
            parts = li.text.split(",", 1)
            try:
                x = int(round(float(parts[0].strip())))
                y = int(round(float(parts[1].strip())))
                points.append((max(0, min(255, y)), max(0, min(255, x))))
            except ValueError:
                continue

    if not points:
        return cloned

    points.sort(key=lambda p: (p[0], p[1]))
    dedup: list[tuple[int, int]] = []
    for px, py in points:
        if dedup and dedup[-1][0] == px:
            dedup[-1] = (px, py)
        else:
            dedup.append((px, py))

    for li in list(seq):
        seq.remove(li)
    for px, py in dedup:
        li = ET.SubElement(seq, f"{{{NS['rdf']}}}li")
        li.text = f"{px}, {py}"
    return cloned


GROUP_LABELS = {
    "wb_light": "WB & Light",
    "curve": "Tone Curve",
    "hsl": "HSL / Color Grade",
    "detail": "Detail / NR",
    "optics": "Vignette / Grain",
}


def classify_crs_group(key: str) -> str | None:
    if key == "Look" or key.startswith(("CameraProfile", "LookParameters")):
        return "Look / Profile"
    for grp in ("hsl", "curve", "wb_light", "detail", "optics"):
        if key.startswith(PREFIX_MAP[grp]):
            return GROUP_LABELS[grp]
    return None


def parse_crs_details(raw_xmp: str) -> list[tuple[str, str, str]]:
    root = ET.fromstring(raw_xmp)
    rdf_elem = root.find(".//rdf:RDF", NS)
    descs = rdf_elem.findall("rdf:Description", NS) if rdf_elem is not None else root.findall(".//rdf:Description", NS)
    if not descs:
        raise ValueError("Không đọc được rdf:Description trong XMP.")

    rows: list[tuple[str, str, str]] = []
    for desc in descs:
        for k_full, v in desc.attrib.items():
            if not k_full.startswith(f"{{{NS['crs']}}}"):
                continue
            k = local_name(k_full)
            grp = classify_crs_group(k)
            if grp is not None:
                rows.append((grp, k, v))

        for child in list(desc):
            if not child.tag.startswith(f"{{{NS['crs']}}}"):
                continue
            k = local_name(child.tag)
            grp = classify_crs_group(k)
            if grp is None:
                continue

            if k == "Look":
                look_name = ""
                look_profile = ""
                for sub in child.iter():
                    if f"{{{NS['crs']}}}Name" in sub.attrib:
                        look_name = sub.attrib[f"{{{NS['crs']}}}Name"]
                    elif local_name(sub.tag) == "Name" and sub.text and sub.text.strip():
                        look_name = sub.text.strip()
                    if f"{{{NS['crs']}}}CameraProfile" in sub.attrib:
                        look_profile = sub.attrib[f"{{{NS['crs']}}}CameraProfile"]
                val = look_name or "(Look)"
                if look_profile:
                    val += f" (Profile: {look_profile})"
                rows.append((grp, k, val))
                continue

            if len(child) > 0:
                lis = [li.text.strip() for li in child.findall(".//rdf:li", NS) if li.text and li.text.strip()]
                if k.startswith("ToneCurvePV2012") and lis:
                    pts = " | ".join(f"({p})" for p in lis)
                    rows.append((grp, k, f"{len(lis)} điểm: {pts}"))
                else:
                    rows.append((grp, k, f"Seq ({len(lis)} mục)"))
            elif child.text and child.text.strip():
                rows.append((grp, k, child.text.strip()))

    order = {
        "WB & Light": 0,
        "Tone Curve": 1,
        "HSL / Color Grade": 2,
        "Detail / NR": 3,
        "Look / Profile": 4,
        "Vignette / Grain": 5,
    }
    rows.sort(key=lambda r: (order.get(r[0], 99), r[1]))
    return rows


def build_preset_xmp(
    raw_xmp: str,
    preset_name: str,
    group_name: str,
    enabled_groups: set[str],
    include_look: bool,
    invert: bool = False,
    as_profile: bool = False,
) -> tuple[str, dict[str, str]]:
    ET.register_namespace("x", NS["x"])
    ET.register_namespace("rdf", NS["rdf"])
    ET.register_namespace("crs", NS["crs"])

    root = ET.fromstring(raw_xmp)
    rdf_elem = root.find(".//rdf:RDF", NS)
    descs = rdf_elem.findall("rdf:Description", NS) if rdf_elem is not None else root.findall(".//rdf:Description", NS)
    if not descs:
        raise ValueError("Không đọc được rdf:Description trong XMP.")

    allowed_prefixes = set()
    for g in enabled_groups:
        allowed_prefixes.update(PREFIX_MAP.get(g, ()))

    def is_allowed(key: str) -> bool:
        if key in EXCLUDE_CRS_KEYS:
            return False
        if key in {"Version", "ProcessVersion", "HasSettings"}:
            return True
        return key.startswith(tuple(allowed_prefixes))

    desc_attrs = {
        f"{{{NS['rdf']}}}about": "",
        f"{{{NS['crs']}}}Version": "19.0.1",
        f"{{{NS['crs']}}}ProcessVersion": "15.4",
        f"{{{NS['crs']}}}HasSettings": "True",
    }
    if as_profile:
        desc_attrs[f"{{{NS['crs']}}}PresetType"] = "Look"
        desc_attrs[f"{{{NS['crs']}}}Cluster"] = ""
        desc_attrs[f"{{{NS['crs']}}}UUID"] = uuid.uuid4().hex.upper()
        desc_attrs[f"{{{NS['crs']}}}SupportsAmount"] = "True"
        desc_attrs[f"{{{NS['crs']}}}SupportsColor"] = "True"
        desc_attrs[f"{{{NS['crs']}}}SupportsMonochrome"] = "False"
        desc_attrs[f"{{{NS['crs']}}}SupportsHighDynamicRange"] = "True"
        desc_attrs[f"{{{NS['crs']}}}SupportsNormalDynamicRange"] = "True"
        desc_attrs[f"{{{NS['crs']}}}SupportsSceneReferred"] = "True"
        desc_attrs[f"{{{NS['crs']}}}SupportsOutputReferred"] = "True"
        desc_attrs[f"{{{NS['crs']}}}CameraModelRestriction"] = ""
    else:
        desc_attrs[f"{{{NS['crs']}}}Name"] = preset_name

    out_root = ET.Element(f"{{{NS['x']}}}xmpmeta", {"x:xmptk": "Exif XMP Preset Tool"})
    out_rdf = ET.SubElement(out_root, f"{{{NS['rdf']}}}RDF")
    out_desc = ET.SubElement(out_rdf, f"{{{NS['rdf']}}}Description", desc_attrs)

    summary: dict[str, str] = {}
    crs_count = 0

    for desc in descs:
        for k_full, v in desc.attrib.items():
            if not k_full.startswith(f"{{{NS['crs']}}}"):
                continue
            k = local_name(k_full)
            if is_allowed(k):
                out_val: str | None = invert_crs_value(k, v) if invert else v
                if out_val is None:
                    continue
                out_desc.set(f"{{{NS['crs']}}}{k}", out_val)
                crs_count += 1
                if k in {"WhiteBalance", "Temperature", "ColorTemperature", "Tint", "Exposure2012", "Contrast2012", "ToneCurveName2012"}:
                    summary[k] = out_val

        for child in list(desc):
            if not child.tag.startswith(f"{{{NS['crs']}}}"):
                continue
            k = local_name(child.tag)

            if k == "Look":
                if not include_look or invert or as_profile:
                    continue
                cloned_look = ET.fromstring(ET.tostring(child, encoding="unicode"))
                out_desc.append(cloned_look)
                look_name = None
                for sub in cloned_look.iter():
                    attr_name = sub.attrib.get(f"{{{NS['crs']}}}Name")
                    if attr_name:
                        look_name = attr_name.strip()
                        break
                    if local_name(sub.tag) == "Name" and sub.text and sub.text.strip():
                        look_name = sub.text.strip()
                        break
                if look_name:
                    summary["Look"] = look_name
                crs_count += 1
                continue

            if not is_allowed(k):
                continue

            if len(child) > 0:
                if invert and k.startswith("ToneCurvePV2012"):
                    cloned = invert_tone_curve_element(child)
                else:
                    cloned = ET.fromstring(ET.tostring(child, encoding="unicode"))
                out_desc.append(cloned)
                crs_count += 1
                summary[k] = f"Seq ({len(cloned.findall('.//rdf:li', NS))} pts)"
            elif child.text and child.text.strip():
                raw_text = child.text.strip()
                out_val = invert_crs_value(k, raw_text) if invert else raw_text
                if out_val is None:
                    continue
                out_desc.set(f"{{{NS['crs']}}}{k}", out_val)
                crs_count += 1

    if crs_count == 0:
        raise ValueError("Không lọc được thông số crs:* nào (kiểm tra lại các checkbox hoặc nguồn XMP).")

    if as_profile:
        name_elem = ET.SubElement(out_desc, f"{{{NS['crs']}}}Name")
        name_alt = ET.SubElement(name_elem, f"{{{NS['rdf']}}}Alt")
        name_li = ET.SubElement(name_alt, f"{{{NS['rdf']}}}li", {"xml:lang": "x-default"})
        name_li.text = preset_name

    if group_name.strip():
        grp_elem = ET.SubElement(out_desc, f"{{{NS['crs']}}}Group")
        alt_elem = ET.SubElement(grp_elem, f"{{{NS['rdf']}}}Alt")
        li_elem = ET.SubElement(alt_elem, f"{{{NS['rdf']}}}li", {"xml:lang": "x-default"})
        li_elem.text = group_name.strip()

    xml_str = ET.tostring(out_root, encoding="unicode")
    xml_str = re.sub(r"><", ">\n  <", xml_str)
    return xml_str, summary


# =============================================================================
# LUT Studio — thuat toan 3D LUT (tu lut_core.py, khong su dung Electron)
# =============================================================================

ACR_B85_ALPHABET = (
    "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    ".-:+=^!/*?`'|()[]{}@%$#"
)
_B85_DECODE_MAP = {ch: idx for idx, ch in enumerate(ACR_B85_ALPHABET)}

LUT_CRS_NS = "http://ns.adobe.com/camera-raw-settings/1.0/"
LUT_RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
LUT_X_NS = "adobe:ns:meta/"

_LUT_DEFAULT_FOOTER = (0, 1, 0, 0, 0, 0, 2.0)


@dataclass
class Lut3D:
    """Canonical 3D LUT stored in R-outer, G-middle, B-inner order (B fastest)."""
    size: int
    data: list[tuple[float, float, float]]
    title: str = ""
    domain_min: tuple[float, float, float] = (0.0, 0.0, 0.0)
    domain_max: tuple[float, float, float] = (1.0, 1.0, 1.0)


def lut_decode_acr_base85(text: str) -> bytes:
    raw = bytearray()
    n = len(text)
    for i in range(0, n, 5):
        chunk = text[i : i + 5]
        if len(chunk) < 2:
            raise ValueError("Invalid Base85 chunk length")
        val = 0
        mult = 1
        for ch in chunk:
            if ch not in _B85_DECODE_MAP:
                raise ValueError(f"Invalid Base85 character: {ch!r}")
            val += _B85_DECODE_MAP[ch] * mult
            mult *= 85
        raw.extend(struct.pack("<I", val)[: len(chunk) - 1])
    return bytes(raw)


def lut_encode_acr_base85(data: bytes) -> str:
    out: list[str] = []
    n = len(data)
    for i in range(0, n, 4):
        chunk = data[i : i + 4]
        k = len(chunk)
        padded = chunk + b"\x00" * (4 - k)
        val = struct.unpack("<I", padded)[0]
        chars: list[str] = []
        for _ in range(k + 1):
            val, rem = divmod(val, 85)
            chars.append(ACR_B85_ALPHABET[rem])
        out.append("".join(chars))
    return "".join(out)


def lut_clamp01(v: float) -> float:
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def lut_resample_lut(lut: Lut3D, target_size: int) -> Lut3D:
    if lut.size == target_size:
        return Lut3D(
            size=lut.size,
            data=list(lut.data),
            title=lut.title,
            domain_min=lut.domain_min,
            domain_max=lut.domain_max,
        )
    if target_size < 2:
        raise ValueError("target_size must be >= 2")
    src_n = lut.size
    src = lut.data
    out: list[tuple[float, float, float]] = []
    scale = (src_n - 1) / (target_size - 1)
    for ri in range(target_size):
        fr = ri * scale
        r0 = min(int(math.floor(fr)), src_n - 2)
        dr = fr - r0
        r1 = r0 + 1
        for gi in range(target_size):
            fg = gi * scale
            g0 = min(int(math.floor(fg)), src_n - 2)
            dg = fg - g0
            g1 = g0 + 1
            for bi in range(target_size):
                fb = bi * scale
                b0 = min(int(math.floor(fb)), src_n - 2)
                db = fb - b0
                b1 = b0 + 1
                c000 = src[(r0 * src_n + g0) * src_n + b0]
                c001 = src[(r0 * src_n + g0) * src_n + b1]
                c010 = src[(r0 * src_n + g1) * src_n + b0]
                c011 = src[(r0 * src_n + g1) * src_n + b1]
                c100 = src[(r1 * src_n + g0) * src_n + b0]
                c101 = src[(r1 * src_n + g0) * src_n + b1]
                c110 = src[(r1 * src_n + g1) * src_n + b0]
                c111 = src[(r1 * src_n + g1) * src_n + b1]
                rgb = [0.0, 0.0, 0.0]
                for ch in range(3):
                    c00 = c000[ch] * (1.0 - db) + c001[ch] * db
                    c01 = c010[ch] * (1.0 - db) + c011[ch] * db
                    c10 = c100[ch] * (1.0 - db) + c101[ch] * db
                    c11 = c110[ch] * (1.0 - db) + c111[ch] * db
                    c0 = c00 * (1.0 - dg) + c01 * dg
                    c1 = c10 * (1.0 - dg) + c11 * dg
                    rgb[ch] = lut_clamp01(c0 * (1.0 - dr) + c1 * dr)
                out.append((rgb[0], rgb[1], rgb[2]))
    return Lut3D(
        size=target_size,
        data=out,
        title=lut.title,
        domain_min=lut.domain_min,
        domain_max=lut.domain_max,
    )


def lut_catmull_rom(p0: float, p1: float, p2: float, p3: float, t: float) -> float:
    t2 = t * t
    t3 = t2 * t
    return 0.5 * (
        (2.0 * p1)
        + (-p0 + p2) * t
        + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
        + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3
    )


def lut_resample_lut_tricubic(lut: Lut3D, target_size: int) -> Lut3D:
    if lut.size == target_size:
        return Lut3D(
            size=lut.size,
            data=list(lut.data),
            title=lut.title,
            domain_min=lut.domain_min,
            domain_max=lut.domain_max,
        )
    if target_size < 2:
        raise ValueError("target_size must be >= 2")
    src_n = lut.size
    src = lut.data
    scale = (src_n - 1) / (target_size - 1)

    def _at(r: int, g: int, b: int) -> tuple[float, float, float]:
        rc = 0 if r < 0 else (src_n - 1 if r >= src_n else r)
        gc = 0 if g < 0 else (src_n - 1 if g >= src_n else g)
        bc = 0 if b < 0 else (src_n - 1 if b >= src_n else b)
        return src[(rc * src_n + gc) * src_n + bc]

    out: list[tuple[float, float, float]] = []
    for ri in range(target_size):
        fr = ri * scale
        r1 = min(int(math.floor(fr)), src_n - 2)
        dr = fr - r1
        for gi in range(target_size):
            fg = gi * scale
            g1 = min(int(math.floor(fg)), src_n - 2)
            dg = fg - g1
            for bi in range(target_size):
                fb = bi * scale
                b1 = min(int(math.floor(fb)), src_n - 2)
                db = fb - b1
                r_vals = [0.0, 0.0, 0.0]
                for ch in range(3):
                    col_r = [0.0, 0.0, 0.0, 0.0]
                    for kr, rr in enumerate((r1 - 1, r1, r1 + 1, r1 + 2)):
                        col_g = [0.0, 0.0, 0.0, 0.0]
                        for kg, gg in enumerate((g1 - 1, g1, g1 + 1, g1 + 2)):
                            p0 = _at(rr, gg, b1 - 1)[ch]
                            p1 = _at(rr, gg, b1)[ch]
                            p2 = _at(rr, gg, b1 + 1)[ch]
                            p3 = _at(rr, gg, b1 + 2)[ch]
                            col_g[kg] = lut_catmull_rom(p0, p1, p2, p3, db)
                        col_r[kr] = lut_catmull_rom(col_g[0], col_g[1], col_g[2], col_g[3], dg)
                    r_vals[ch] = lut_clamp01(
                        lut_catmull_rom(col_r[0], col_r[1], col_r[2], col_r[3], dr)
                    )
                out.append((r_vals[0], r_vals[1], r_vals[2]))
    return Lut3D(
        size=target_size,
        data=out,
        title=lut.title,
        domain_min=lut.domain_min,
        domain_max=lut.domain_max,
    )


def lut_smooth_lut(lut: Lut3D, *, strength: float = 0.35, protect_edges: bool = True) -> Lut3D:
    s = max(0.0, min(1.0, strength))
    if s == 0.0 or lut.size < 3:
        return Lut3D(
            size=lut.size,
            data=list(lut.data),
            title=lut.title,
            domain_min=lut.domain_min,
            domain_max=lut.domain_max,
        )
    n = lut.size
    iterations = 1 + int(round(s * 6))
    base_alpha = 0.15 + 0.65 * s
    cur = list(lut.data)
    for _ in range(iterations):
        nxt = list(cur)
        for r in range(n):
            for g in range(n):
                for b in range(n):
                    on_r = r == 0 or r == n - 1
                    on_g = g == 0 or g == n - 1
                    on_b = b == 0 or b == n - 1
                    boundary_axes = int(on_r) + int(on_g) + int(on_b)
                    if protect_edges:
                        if boundary_axes >= 2:
                            continue
                        d_min = min(r, n - 1 - r, g, n - 1 - g, b, n - 1 - b)
                        if d_min == 0:
                            local_alpha = base_alpha * 0.25
                        elif d_min == 1:
                            local_alpha = base_alpha * 0.65
                        else:
                            local_alpha = base_alpha
                    else:
                        local_alpha = base_alpha
                    acc_r = 0.0
                    acc_g = 0.0
                    acc_b = 0.0
                    count = 0
                    for dr, dg, db in (
                        (-1, 0, 0), (1, 0, 0),
                        (0, -1, 0), (0, 1, 0),
                        (0, 0, -1), (0, 0, 1),
                    ):
                        rr = r + dr
                        gg = g + dg
                        bb = b + db
                        if 0 <= rr < n and 0 <= gg < n and 0 <= bb < n:
                            vr, vg, vb = cur[(rr * n + gg) * n + bb]
                            acc_r += vr
                            acc_g += vg
                            acc_b += vb
                            count += 1
                    if count > 0:
                        idx = (r * n + g) * n + b
                        cr, cg, cb = cur[idx]
                        avg_r = acc_r / count
                        avg_g = acc_g / count
                        avg_b = acc_b / count
                        nxt[idx] = (
                            lut_clamp01(cr * (1.0 - local_alpha) + avg_r * local_alpha),
                            lut_clamp01(cg * (1.0 - local_alpha) + avg_g * local_alpha),
                            lut_clamp01(cb * (1.0 - local_alpha) + avg_b * local_alpha),
                        )
        cur = nxt
    return Lut3D(
        size=n,
        data=cur,
        title=lut.title,
        domain_min=lut.domain_min,
        domain_max=lut.domain_max,
    )


# -----------------------------------------------------------------------------
# Adobe Camera Raw .xmp codec
# -----------------------------------------------------------------------------
def lut_read_xmp(path: str | Path) -> tuple[Lut3D, dict[str, str]]:
    p = Path(path)
    tree = ET.parse(p)
    root = tree.getroot()
    desc = root.find(f".//{{{LUT_RDF_NS}}}Description")
    if desc is None:
        raise ValueError(f"No rdf:Description found in {p}")
    meta: dict[str, str] = {}
    rgb_table_id: str | None = None
    table_payload: str | None = None
    for k, v in desc.attrib.items():
        short = k.split("}")[-1] if "}" in k else k
        if short == "RGBTable":
            rgb_table_id = v.strip()
        elif short.startswith("Table_"):
            meta[short] = v
        else:
            meta[short] = v
    if not rgb_table_id:
        raise ValueError(f"No crs:RGBTable attribute found in {p}")
    table_key = f"Table_{rgb_table_id}"
    table_payload = meta.pop(table_key, None)
    if table_payload is None:
        raise ValueError(f"No crs:{table_key} attribute found in {p}")
    raw = lut_decode_acr_base85(table_payload.strip())
    if len(raw) < 5:
        raise ValueError("Decoded Table payload is too short")
    uncomp_size = struct.unpack("<I", raw[:4])[0]
    dec = zlib.decompress(raw[4:])
    if len(dec) != uncomp_size:
        raise ValueError(
            f"Decompressed size mismatch: expected {uncomp_size}, got {len(dec)}"
        )
    md5_hex = hashlib.md5(dec).hexdigest().upper()
    if md5_hex != rgb_table_id.upper():
        raise ValueError(
            f"MD5 mismatch: RGBTable={rgb_table_id}, computed={md5_hex}"
        )
    ver1, ver2, channels, n = struct.unpack("<4I", dec[:16])
    if channels != 3 or n < 2:
        raise ValueError(f"Unsupported LUT header: {(ver1, ver2, channels, n)}")
    expected_lut_bytes = n * n * n * 3 * 2
    lut_bytes = dec[16 : 16 + expected_lut_bytes]
    if len(lut_bytes) != expected_lut_bytes:
        raise ValueError(
            f"Unexpected LUT byte length: {len(lut_bytes)} != {expected_lut_bytes}"
        )
    deltas = struct.unpack(f"<{n * n * n * 3}H", lut_bytes)
    data: list[tuple[float, float, float]] = []
    denom = n - 1
    id_table = [round(i * 65535 / denom) for i in range(n)]
    idx = 0
    for r in range(n):
        id_r = id_table[r]
        for g in range(n):
            id_g = id_table[g]
            for b in range(n):
                id_b = id_table[b]
                out_r = (id_r + deltas[idx]) & 0xFFFF
                out_g = (id_g + deltas[idx + 1]) & 0xFFFF
                out_b = (id_b + deltas[idx + 2]) & 0xFFFF
                data.append((out_r / 65535.0, out_g / 65535.0, out_b / 65535.0))
                idx += 3
    meta["RGBTable"] = rgb_table_id
    meta["LUTSize"] = str(n)
    return Lut3D(size=n, data=data, title=p.stem), meta


def lut_write_xmp(
    lut: Lut3D,
    path: str | Path,
    *,
    cluster: str = "",
    copyright_text: str = "",
    contact_info: str = "",
    supports_amount: bool = True,
    preset_uuid: str | None = None,
) -> str:
    n = lut.size
    denom = n - 1
    id_table = [round(i * 65535 / denom) for i in range(n)]
    deltas = bytearray(n * n * n * 6)
    offset = 0
    idx = 0
    for r in range(n):
        id_r = id_table[r]
        for g in range(n):
            id_g = id_table[g]
            for b in range(n):
                id_b = id_table[b]
                out_r, out_g, out_b = lut.data[idx]
                u_r = round(lut_clamp01(out_r) * 65535)
                u_g = round(lut_clamp01(out_g) * 65535)
                u_b = round(lut_clamp01(out_b) * 65535)
                d_r = (u_r - id_r) & 0xFFFF
                d_g = (u_g - id_g) & 0xFFFF
                d_b = (u_b - id_b) & 0xFFFF
                struct.pack_into("<3H", deltas, offset, d_r, d_g, d_b)
                offset += 6
                idx += 1
    header = struct.pack("<4I", 1, 1, 3, n)
    footer = struct.pack("<6If", *_LUT_DEFAULT_FOOTER)
    raw_payload = header + bytes(deltas) + footer
    md5_hex = hashlib.md5(raw_payload).hexdigest().upper()
    compressed = zlib.compress(raw_payload, level=6)
    framed = struct.pack("<I", len(raw_payload)) + compressed
    b85_str = lut_encode_acr_base85(framed)
    uid = (preset_uuid or uuid.uuid4().hex).upper()
    amt_str = "True" if supports_amount else "False"
    esc_map = {'"': '&quot;'}
    xml_lines = [
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Adobe XMP Core 5.6-c140'
        ' 79.160451, 2017/05/06-01:08:21        ">',
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">',
        '  <rdf:Description rdf:about=""',
        '    xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"',
        '   crs:PresetType="Look"',
        f'   crs:Cluster="{escape_xml(cluster, esc_map)}"',
        f'   crs:UUID="{uid}"',
        f'   crs:SupportsAmount="{amt_str}"',
        '   crs:SupportsColor="True"',
        '   crs:SupportsMonochrome="True"',
        '   crs:SupportsHighDynamicRange="True"',
        '   crs:SupportsNormalDynamicRange="True"',
        '   crs:SupportsSceneReferred="True"',
        '   crs:SupportsOutputReferred="True"',
        '   crs:CameraModelRestriction=""',
        f'   crs:Copyright="{escape_xml(copyright_text, esc_map)}"',
        f'   crs:ContactInfo="{escape_xml(contact_info, esc_map)}"',
        '   crs:Version="10.3"',
        '   crs:ProcessVersion="10.0"',
        '   crs:ConvertToGrayscale="False"',
        f'   crs:RGBTable="{md5_hex}"',
        f'   crs:Table_{md5_hex}="{b85_str}"',
        '   crs:HasSettings="True"/>',
        " </rdf:RDF>",
        "</x:xmpmeta>",
        "",
    ]
    Path(path).write_text("\n".join(xml_lines), encoding="utf-8")
    return md5_hex


def escape_xml(text: str, esc_map: dict[str, str]) -> str:
    out = []
    for ch in text:
        if ch == '&':
            out.append('&amp;')
        elif ch == '<':
            out.append('&lt;')
        elif ch == '>':
            out.append('&gt;')
        elif ch == '"':
            out.append('&quot;')
        else:
            out.append(ch)
    return ''.join(out)


# -----------------------------------------------------------------------------
# .cube 3D LUT codec
# -----------------------------------------------------------------------------
def lut_read_cube(path: str | Path) -> Lut3D:
    p = Path(path)
    title = p.stem
    size: int | None = None
    dmin = (0.0, 0.0, 0.0)
    dmax = (1.0, 1.0, 1.0)
    cube_entries: list[tuple[float, float, float]] = []
    with p.open("r", encoding="utf-8-sig", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            upper = line.upper()
            if upper.startswith("TITLE"):
                rest = line[5:].strip()
                if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
                    rest = rest[1:-1]
                title = rest or title
            elif upper.startswith("LUT_3D_SIZE"):
                size = int(line.split()[1])
            elif upper.startswith("LUT_1D_SIZE"):
                raise ValueError("1D .cube LUTs are not supported (only 3D .cube LUTs)")
            elif upper.startswith("DOMAIN_MIN"):
                parts = line.split()
                dmin = (float(parts[1]), float(parts[2]), float(parts[3]))
            elif upper.startswith("DOMAIN_MAX"):
                parts = line.split()
                dmax = (float(parts[1]), float(parts[2]), float(parts[3]))
            elif upper.startswith("LUT_3D_INPUT_RANGE"):
                continue
            else:
                parts = line.split()
                if len(parts) == 3:
                    cube_entries.append(
                        (float(parts[0]), float(parts[1]), float(parts[2]))
                    )
    if size is None:
        raise ValueError(f"Missing LUT_3D_SIZE in {p}")
    if len(cube_entries) != size**3:
        raise ValueError(
            f"Expected {size ** 3} entries in {p}, found {len(cube_entries)}"
        )
    spans = [
        (dmax[i] - dmin[i]) if abs(dmax[i] - dmin[i]) > 1e-9 else 1.0
        for i in range(3)
    ]
    canonical: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)] * (size**3)
    for b in range(size):
        for g in range(size):
            for r in range(size):
                src_idx = (b * size + g) * size + r
                dst_idx = (r * size + g) * size + b
                vr, vg, vb = cube_entries[src_idx]
                canonical[dst_idx] = (
                    lut_clamp01((vr - dmin[0]) / spans[0]),
                    lut_clamp01((vg - dmin[1]) / spans[1]),
                    lut_clamp01((vb - dmin[2]) / spans[2]),
                )
    return Lut3D(
        size=size,
        data=canonical,
        title=title,
        domain_min=dmin,
        domain_max=dmax,
    )


def lut_write_cube(lut: Lut3D, path: str | Path, *, title: str | None = None) -> None:
    n = lut.size
    lut_title = title or lut.title or Path(path).stem
    lines = [
        f'TITLE "{lut_title}"',
        f"LUT_3D_SIZE {n}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
        "",
    ]
    for b in range(n):
        for g in range(n):
            for r in range(n):
                vr, vg, vb = lut.data[(r * n + g) * n + b]
                lines.append(f"{vr:.6f} {vg:.6f} {vb:.6f}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


# -----------------------------------------------------------------------------
# .3dl (Autodesk / Lustre) 3D LUT codec
# -----------------------------------------------------------------------------
def lut_infer_3dl_max(max_val: int) -> int:
    for bits in (8, 10, 12, 14, 16):
        limit = (1 << bits) - 1
        if max_val <= limit:
            return limit
    return 65535


def lut_read_3dl(path: str | Path) -> Lut3D:
    p = Path(path)
    rows: list[list[int]] = []
    shaper_len: int | None = None
    with p.open("r", encoding="utf-8-sig", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            upper = line.upper()
            if upper.startswith("3DMESH") or upper.startswith("MESH"):
                continue
            parts = line.split()
            if not all(part.lstrip("-").isdigit() for part in parts):
                continue
            nums = [int(x) for x in parts]
            if len(nums) > 3 and shaper_len is None:
                shaper_len = len(nums)
            elif len(nums) == 3:
                rows.append(nums)
    if not rows:
        raise ValueError(f"No 3D LUT entries found in {p}")
    if shaper_len is not None and shaper_len**3 == len(rows):
        n = shaper_len
    else:
        n = round(len(rows) ** (1 / 3))
        if n**3 != len(rows):
            raise ValueError(
                f"Entry count {len(rows)} in {p} is not a valid N^3 cube"
            )
    max_found = max(max(row) for row in rows)
    scale_max = lut_infer_3dl_max(max_found)
    data = [
        (
            lut_clamp01(r / scale_max),
            lut_clamp01(g / scale_max),
            lut_clamp01(b / scale_max),
        )
        for r, g, b in rows
    ]
    return Lut3D(size=n, data=data, title=p.stem)


def lut_write_3dl(lut: Lut3D, path: str | Path, *, bit_depth: int = 12) -> None:
    if bit_depth not in (10, 12, 16):
        raise ValueError("bit_depth must be 10, 12, or 16")
    n = lut.size
    out_max = (1 << bit_depth) - 1
    shaper = " ".join(str(round(i * 1023 / (n - 1))) for i in range(n))
    lines = [
        f"# Created from {lut.title or Path(path).stem}",
        "3DMESH",
        f"Mesh {n} {bit_depth}",
        shaper,
    ]
    for vr, vg, vb in lut.data:
        ir = round(lut_clamp01(vr) * out_max)
        ig = round(lut_clamp01(vg) * out_max)
        ib = round(lut_clamp01(vb) * out_max)
        lines.append(f"{ir} {ig} {ib}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


# -----------------------------------------------------------------------------
# High-level conversion dispatcher
# -----------------------------------------------------------------------------
def lut_load_lut(path: str | Path) -> tuple[Lut3D, dict[str, str]]:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".xmp":
        return lut_read_xmp(p)
    if ext == ".cube":
        return lut_read_cube(p), {}
    if ext == ".3dl":
        return lut_read_3dl(p), {}
    raise ValueError(f"Unsupported input format: {ext}")


def lut_convert_file(
    src_path: str | Path,
    dst_path: str | Path,
    *,
    target_size: int | None = None,
    bit_depth_3dl: int = 12,
    cluster: str = "",
    copyright_text: str = "",
    contact_info: str = "",
    supports_amount: bool = True,
) -> dict[str, str]:
    src = Path(src_path)
    dst = Path(dst_path)
    lut, src_meta = lut_load_lut(src)
    orig_size = lut.size
    if target_size is not None and target_size != lut.size:
        lut = lut_resample_lut(lut, target_size)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ext = dst.suffix.lower()
    info: dict[str, str] = {
        "src": str(src),
        "dst": str(dst),
        "orig_size": str(orig_size),
        "out_size": str(lut.size),
    }
    if ext == ".xmp":
        md5_hex = lut_write_xmp(
            lut,
            dst,
            cluster=cluster or src_meta.get("Cluster", ""),
            copyright_text=copyright_text or src_meta.get("Copyright", ""),
            contact_info=contact_info or src_meta.get("ContactInfo", ""),
            supports_amount=supports_amount,
        )
        info["rgb_table"] = md5_hex
    elif ext == ".cube":
        lut_write_cube(lut, dst, title=lut.title or src.stem)
    elif ext == ".3dl":
        lut_write_3dl(lut, dst, bit_depth=bit_depth_3dl)
    else:
        raise ValueError(f"Unsupported output format: {ext}")
    return info


def lut_smooth_file(
    src_path: str | Path,
    dst_path: str | Path,
    *,
    strength: float = 0.35,
    protect_edges: bool = True,
    target_size: int | None = None,
    use_tricubic: bool = True,
    bit_depth_3dl: int = 12,
) -> dict[str, str]:
    src = Path(src_path)
    dst = Path(dst_path)
    if src.suffix.lower() != dst.suffix.lower():
        raise ValueError("Output format must match input format for smoothing")
    lut, src_meta = lut_load_lut(src)
    orig_size = lut.size
    if target_size is not None and target_size != lut.size:
        lut = (
            lut_resample_lut_tricubic(lut, target_size)
            if use_tricubic
            else lut_resample_lut(lut, target_size)
        )
    lut = lut_smooth_lut(lut, strength=strength, protect_edges=protect_edges)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lower()
    info: dict[str, str] = {
        "src": str(src),
        "dst": str(dst),
        "orig_size": str(orig_size),
        "out_size": str(lut.size),
    }
    if ext == ".xmp":
        supports_amt = src_meta.get("SupportsAmount", "True").lower() != "false"
        md5_hex = lut_write_xmp(
            lut,
            dst,
            cluster=src_meta.get("Cluster", ""),
            copyright_text=src_meta.get("Copyright", ""),
            contact_info=src_meta.get("ContactInfo", ""),
            supports_amount=supports_amt,
        )
        info["rgb_table"] = md5_hex
    elif ext == ".cube":
        lut_write_cube(lut, dst, title=lut.title or src.stem)
    elif ext == ".3dl":
        lut_write_3dl(lut, dst, bit_depth=bit_depth_3dl)
    else:
        raise ValueError(f"Unsupported format: {ext}")
    return info


def lut_apply_lut_to_image(image: Image.Image, lut: Lut3D) -> Image.Image:
    rgb_img = image.convert("RGB")
    arr = np.asarray(rgb_img, dtype=np.float32) / 255.0
    n = lut.size
    table = np.asarray(lut.data, dtype=np.float32).reshape((n, n, n, 3))
    scaled = np.clip(arr, 0.0, 1.0) * (n - 1)
    idx0 = np.floor(scaled).astype(np.int32)
    idx0 = np.minimum(idx0, n - 2)
    d = scaled - idx0
    r0, g0, b0 = idx0[..., 0], idx0[..., 1], idx0[..., 2]
    r1, g1, b1 = r0 + 1, g0 + 1, b0 + 1
    dr = d[..., 0:1]
    dg = d[..., 1:2]
    db = d[..., 2:3]
    c000 = table[r0, g0, b0]
    c001 = table[r0, g0, b1]
    c010 = table[r0, g1, b0]
    c011 = table[r0, g1, b1]
    c100 = table[r1, g0, b0]
    c101 = table[r1, g0, b1]
    c110 = table[r1, g1, b0]
    c111 = table[r1, g1, b1]
    c00 = c000 * (1.0 - db) + c001 * db
    c01 = c010 * (1.0 - db) + c011 * db
    c10 = c100 * (1.0 - db) + c101 * db
    c11 = c110 * (1.0 - db) + c111 * db
    c0 = c00 * (1.0 - dg) + c01 * dg
    c1 = c10 * (1.0 - dg) + c11 * dg
    out = np.clip(c0 * (1.0 - dr) + c1 * dr, 0.0, 1.0)
    out_u8 = np.round(out * 255.0).astype(np.uint8)
    return Image.fromarray(out_u8, mode="RGB")


def lut_image_to_pixmap(img: Image.Image, max_dim: int = 900) -> QPixmap:
    if max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.LANCZOS)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    ba = buf.data()
    pixmap = QPixmap()
    pixmap.loadFromData(ba, "PNG")
    return pixmap


class LutStudioTab(QWidget):
    """Tab LUT Studio: chuyen doi & lam muot 3D LUT (.xmp / .cube / .3dl)."""

    def __init__(self) -> None:
        super().__init__()
        self.convert_files: list[str] = []
        self.smooth_lut_path: str = ""
        self.smooth_image_path: str | None = None
        self._build_ui()

    def _build_ui(self) -> None:
        self.setObjectName("card")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame()
        header.setObjectName("card")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(16, 14, 16, 14)
        header_layout.setSpacing(6)
        lbl_title = QLabel("LUT Studio")
        lbl_title.setStyleSheet("font-size: 15pt; font-weight: bold; color: #e6edf3;")
        lbl_sub = QLabel("Chuyen doi & lam muot bang mau 3D LUT (.xmp / .cube / .3dl)")
        lbl_sub.setObjectName("muted")
        header_layout.addWidget(lbl_title)
        header_layout.addWidget(lbl_sub)
        root.addWidget(header)

        self.sub_nb = QTabWidget()
        self.sub_nb.setTabPosition(QTabWidget.TabPosition.North)
        root.addWidget(self.sub_nb, stretch=1)

        self.tab_convert = self._build_convert_tab()
        self.tab_smooth = self._build_smooth_tab()
        self.sub_nb.addTab(self.tab_convert, "Chuyen doi")
        self.sub_nb.addTab(self.tab_smooth, "Lam muot")

    def _build_convert_tab(self) -> QWidget:
        w = QWidget()
        w.setObjectName("card")
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: file list
        left = QFrame()
        left.setObjectName("card")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(14, 12, 14, 12)
        left_layout.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("Tap tin LUT"))
        hdr.addStretch()
        btn_add_files = QPushButton("Them tap tin…")
        btn_add_files.clicked.connect(self._cv_add_files)
        btn_add_folder = QPushButton("Them thu muc…")
        btn_add_folder.clicked.connect(self._cv_add_folder)
        btn_clear = QPushButton("Xoa het")
        btn_clear.clicked.connect(self._cv_clear_files)
        hdr.addWidget(btn_add_files)
        hdr.addWidget(btn_add_folder)
        hdr.addWidget(btn_clear)
        left_layout.addLayout(hdr)

        self.cv_file_list = QTreeWidget()
        self.cv_file_list.setColumnCount(2)
        self.cv_file_list.setHeaderLabels(["Tap tin", "Dinh dang"])
        self.cv_file_list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.cv_file_list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.cv_file_list.setColumnWidth(1, 70)
        self.cv_file_list.setRootIsDecorated(False)
        self.cv_file_list.setSelectionMode(QTreeWidget.SelectionMode.NoSelection)
        left_layout.addWidget(self.cv_file_list, stretch=1)

        self.cv_summary = QLabel("Chua co tap tin nao")
        self.cv_summary.setObjectName("muted")
        left_layout.addWidget(self.cv_summary)

        btn_remove = QPushButton("Xoa tap tin chon")
        btn_remove.clicked.connect(self._cv_remove_selected)
        left_layout.addWidget(btn_remove)

        splitter.addWidget(left)

        # Right: settings
        right = QFrame()
        right.setObjectName("card")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(14, 12, 14, 12)
        right_layout.setSpacing(10)

        # Output format
        lbl_fmt = QLabel("Dinh dang dau ra")
        lbl_fmt.setObjectName("muted")
        right_layout.addWidget(lbl_fmt)
        self.cv_seg_xmp = QPushButton(".xmp")
        self.cv_seg_xmp.setCheckable(True)
        self.cv_seg_xmp.setChecked(True)
        self.cv_seg_cube = QPushButton(".cube")
        self.cv_seg_cube.setCheckable(True)
        self.cv_seg_3dl = QPushButton(".3dl")
        self.cv_seg_3dl.setCheckable(True)
        seg_row = QHBoxLayout()
        seg_row.addWidget(self.cv_seg_xmp)
        seg_row.addWidget(self.cv_seg_cube)
        seg_row.addWidget(self.cv_seg_3dl)
        right_layout.addLayout(seg_row)
        self.cv_seg_xmp.clicked.connect(lambda: self._cv_set_out_ext("xmp"))
        self.cv_seg_cube.clicked.connect(lambda: self._cv_set_out_ext("cube"))
        self.cv_seg_3dl.clicked.connect(lambda: self._cv_set_out_ext("3dl"))
        self.cv_out_ext = "xmp"

        # Grid size
        lbl_grid = QLabel("Kich thutch lưới")
        lbl_grid.setObjectName("muted")
        row_grid = QHBoxLayout()
        row_grid.addWidget(lbl_grid)
        self.cv_grid_combo = QComboBox()
        self.cv_grid_combo.addItems([
            "Giu nguyen (Original)",
            "11×11×11", "17×17×17", "32×32×32", "33×33×33", "64×64×64",
        ])
        self.cv_grid_combo.setCurrentIndex(3)
        row_grid.addWidget(self.cv_grid_combo, stretch=1)
        right_layout.addLayout(row_grid)
        self.cv_grid_hint = QLabel("Khuyen dung: 32 cho Adobe Camera Raw")
        self.cv_grid_hint.setObjectName("muted")
        right_layout.addWidget(self.cv_grid_hint)

        # XMP options frame
        self.cv_fmt_xmp = QFrame()
        self.cv_fmt_xmp.setObjectName("card")
        xmp_layout = QVBoxLayout(self.cv_fmt_xmp)
        xmp_layout.setContentsMargins(10, 10, 10, 10)
        xmp_layout.setSpacing(6)
        self.cv_xmp_cluster = QLineEdit()
        self.cv_xmp_cluster.setPlaceholderText("Nhom / cluster (tuychon)")
        self.cv_xmp_supports = QCheckBox("Ho tro Amount (SupportsAmount)")
        self.cv_xmp_supports.setChecked(True)
        self.cv_xmp_copyright = QLineEdit()
        self.cv_xmp_copyright.setPlaceholderText("Ban quyen (tuychon)")
        self.cv_xmp_contact = QLineEdit()
        self.cv_xmp_contact.setPlaceholderText("Contact (tuychon)")
        for lbl_text, wdt in [
            ("Cluster", self.cv_xmp_cluster),
            ("Copyright", self.cv_xmp_copyright),
            ("Thong tin lien he", self.cv_xmp_contact),
        ]:
            l = QLabel(lbl_text)
            l.setObjectName("muted")
            row = QHBoxLayout()
            row.addWidget(l)
            row.addWidget(wdt, stretch=1)
            xmp_layout.addLayout(row)
        xmp_layout.addWidget(self.cv_xmp_supports)
        right_layout.addWidget(self.cv_fmt_xmp)

        # 3dl options
        self.cv_fmt_3dl = QFrame()
        self.cv_fmt_3dl.setObjectName("card")
        self.cv_fmt_3dl.hide()
        d3dl_layout = QVBoxLayout(self.cv_fmt_3dl)
        d3dl_layout.setContentsMargins(10, 10, 10, 10)
        d3dl_layout.setSpacing(6)
        lbl_3dl = QLabel("Do sau bit (.3dl)")
        lbl_3dl.setObjectName("muted")
        row_3dl = QHBoxLayout()
        row_3dl.addWidget(lbl_3dl)
        self.cv_3dl_bit = QComboBox()
        self.cv_3dl_bit.addItems(["12-bit", "16-bit"])
        row_3dl.addWidget(self.cv_3dl_bit, stretch=1)
        d3dl_layout.addLayout(row_3dl)
        right_layout.addWidget(self.cv_fmt_3dl)

        # cube hint
        self.cv_fmt_cube = QFrame()
        self.cv_fmt_cube.setObjectName("card")
        self.cv_fmt_cube.hide()
        cube_layout = QVBoxLayout(self.cv_fmt_cube)
        cube_layout.setContentsMargins(10, 10, 10, 10)
        cube_hint = QLabel("Dinh dang .cube khong co them tuy chon. Luoi duoc nang cap boi noi suy ba tuyen tinh.")
        cube_hint.setObjectName("muted")
        cube_hint.setWordWrap(True)
        cube_layout.addWidget(cube_hint)
        right_layout.addWidget(self.cv_fmt_cube)

        # Output dir
        lbl_out = QLabel("Thu muc xuat")
        lbl_out.setObjectName("muted")
        right_layout.addWidget(lbl_out)
        out_row = QHBoxLayout()
        self.cv_out_dir = QLineEdit()
        self.cv_out_dir.setPlaceholderText("Mac dinh: cung thu muc voi tap tin goc")
        btn_out_dir = QPushButton("Chon…")
        btn_out_dir.clicked.connect(self._cv_pick_out_dir)
        out_row.addWidget(self.cv_out_dir, stretch=1)
        out_row.addWidget(btn_out_dir)
        right_layout.addLayout(out_row)

        self.cv_auto_open = QCheckBox("Tu dong mo thu muc xuat sau khi chuyen doi")
        self.cv_auto_open.setChecked(True)
        right_layout.addWidget(self.cv_auto_open)

        cv_btn_row = QHBoxLayout()
        cv_btn_row.setSpacing(8)
        self.btn_cv_convert = QPushButton("Chuyen doi")
        self.btn_cv_convert.setObjectName("accent")
        self.btn_cv_convert.setFixedHeight(40)
        self.btn_cv_convert.setEnabled(False)
        self.btn_cv_convert.clicked.connect(self._cv_run_convert)

        self.btn_cv_export_lr = QPushButton("Export LR profile")
        self.btn_cv_export_lr.setFixedHeight(40)
        self.btn_cv_export_lr.setEnabled(False)
        self.btn_cv_export_lr.clicked.connect(self._cv_export_lr_profile)

        cv_btn_row.addWidget(self.btn_cv_convert, stretch=1)
        cv_btn_row.addWidget(self.btn_cv_export_lr, stretch=1)
        right_layout.addLayout(cv_btn_row)

        self.cv_log = QTextEdit()
        self.cv_log.setReadOnly(True)
        self.cv_log.setMaximumHeight(150)
        right_layout.addWidget(self.cv_log)

        right_layout.addStretch()
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)

        layout.addWidget(splitter)
        return w

    def _build_smooth_tab(self) -> QWidget:
        w = QWidget()
        w.setObjectName("card")
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: settings
        left = QFrame()
        left.setObjectName("card")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(14, 12, 14, 12)
        left_layout.setSpacing(10)

        # LUT file
        lbl_lut = QLabel("Tap tin LUT")
        lbl_lut.setObjectName("muted")
        lut_row = QHBoxLayout()
        lut_row.addWidget(lbl_lut)
        self.sm_lut_input = QLineEdit()
        self.sm_lut_input.setReadOnly(True)
        self.sm_lut_input.setPlaceholderText("Chua chon LUT")
        btn_pick_lut = QPushButton("Chon…")
        btn_pick_lut.clicked.connect(self._sm_pick_lut)
        lut_row.addWidget(self.sm_lut_input, stretch=1)
        lut_row.addWidget(btn_pick_lut)
        left_layout.addLayout(lut_row)
        self.sm_lut_info = QLabel("")
        self.sm_lut_info.setObjectName("muted")
        left_layout.addWidget(self.sm_lut_info)

        # Image
        lbl_img = QLabel("Anh xem truoc")
        lbl_img.setObjectName("muted")
        img_row = QHBoxLayout()
        img_row.addWidget(lbl_img)
        self.sm_img_input = QLineEdit()
        self.sm_img_input.setReadOnly(True)
        self.sm_img_input.setPlaceholderText("Chua chon anh")
        btn_pick_img = QPushButton("Chon…")
        btn_pick_img.clicked.connect(self._sm_pick_image)
        btn_gradient = QPushButton("Gradient test")
        btn_gradient.clicked.connect(self._sm_use_gradient)
        img_row.addWidget(self.sm_img_input, stretch=1)
        img_row.addWidget(btn_pick_img)
        img_row.addWidget(btn_gradient)
        left_layout.addLayout(img_row)

        # Strength
        lbl_str = QLabel("Muc lam muot")
        lbl_str.setObjectName("muted")
        str_row = QHBoxLayout()
        str_row.addWidget(lbl_str)
        self.sm_strength = QSlider(Qt.Orientation.Horizontal)
        self.sm_strength.setRange(0, 100)
        self.sm_strength.setValue(65)
        self.sm_strength.valueChanged.connect(self._sm_refresh_strength)
        self.sm_strength_pct = QLabel("65%")
        self.sm_strength_pct.setStyleSheet("color: #82d896;")
        str_row.addWidget(self.sm_strength, stretch=1)
        str_row.addWidget(self.sm_strength_pct)
        left_layout.addLayout(str_row)
        self.sm_strength_desc = QLabel("Khuyen dung")
        self.sm_strength_desc.setObjectName("muted")
        left_layout.addWidget(self.sm_strength_desc)

        self.sm_protect = QCheckBox("Bao ve bien (protect edges)")
        self.sm_protect.setChecked(True)
        left_layout.addWidget(self.sm_protect)
        self.sm_tricubic = QCheckBox("Noi suy Catmull-Rom ba chieu (tricubic)")
        self.sm_tricubic.setChecked(True)
        left_layout.addWidget(self.sm_tricubic)

        lbl_size = QLabel("Kich thutch luoi")
        lbl_size.setObjectName("muted")
        row_size = QHBoxLayout()
        row_size.addWidget(lbl_size)
        self.sm_size_combo = QComboBox()
        self.sm_size_combo.addItems([
            "Giu nguyen (Original)",
            "11×11×11", "17×17×17", "32×32×32", "33×33×33", "64×64×64",
        ])
        self.sm_size_combo.setCurrentIndex(0)
        row_size.addWidget(self.sm_size_combo, stretch=1)
        left_layout.addLayout(row_size)

        lbl_out = QLabel("Thu muc xuat")
        lbl_out.setObjectName("muted")
        out_row = QHBoxLayout()
        out_row.addWidget(lbl_out)
        self.sm_out_dir = QLineEdit()
        self.sm_out_dir.setPlaceholderText("Mac dinh: cung thu muc, them hoto _smooth")
        btn_out = QPushButton("Chon…")
        btn_out.clicked.connect(self._sm_pick_out_dir)
        out_row.addWidget(self.sm_out_dir, stretch=1)
        out_row.addWidget(btn_out)
        left_layout.addLayout(out_row)

        self.btn_sm_smooth = QPushButton("Lam muot")
        self.btn_sm_smooth.setObjectName("accent")
        self.btn_sm_smooth.setFixedHeight(40)
        self.btn_sm_smooth.setEnabled(False)
        self.btn_sm_smooth.clicked.connect(self._sm_run_smooth)
        left_layout.addWidget(self.btn_sm_smooth)

        self.sm_log = QTextEdit()
        self.sm_log.setReadOnly(True)
        self.sm_log.setMaximumHeight(120)
        left_layout.addWidget(self.sm_log)

        left_layout.addStretch()
        splitter.addWidget(left)

        # Right: preview
        right = QFrame()
        right.setObjectName("card")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(14, 12, 14, 12)
        right_layout.setSpacing(8)

        preview_head = QHBoxLayout()
        preview_head.addWidget(QLabel("Xem truoc"))
        preview_head.addStretch()
        btn_sync = QPushButton("Dong bo khung nhin")
        btn_sync.setFixedHeight(28)
        preview_head.addWidget(btn_sync)
        right_layout.addLayout(preview_head)

        preview_grid = QHBoxLayout()
        preview_grid.setSpacing(12)

        self.sm_pv_before = self._make_preview_box("Truoc")
        self.sm_pv_after = self._make_preview_box("Sau (da lam muot)")
        preview_grid.addWidget(self.sm_pv_before, stretch=1)
        preview_grid.addWidget(self.sm_pv_after, stretch=1)
        right_layout.addLayout(preview_grid, stretch=1)

        hint = QLabel("Con lan: phong to/thu nho quanh con tro · Keo chuot: di chuyen · Nhap dua: dat lai")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        right_layout.addWidget(hint)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)

        layout.addWidget(splitter)
        return w

    def _make_preview_box(self, label: str) -> QFrame:
        box = QFrame()
        box.setObjectName("card")
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(10, 10, 10, 10)
        box_layout.setSpacing(6)

        head = QHBoxLayout()
        lbl = QLabel(label)
        lbl.setStyleSheet("font-weight: bold; color: #8b949e; font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px;")
        head.addWidget(lbl)
        head.addStretch()
        zoom_lbl = QLabel("100%")
        zoom_lbl.setObjectName("muted")
        head.addWidget(zoom_lbl)
        box_layout.addLayout(head)

        wrap = QFrame()
        wrap.setObjectName("card")
        wrap.setMinimumSize(320, 240)
        wrap_layout = QVBoxLayout(wrap)
        wrap_layout.setContentsMargins(0, 0, 0, 0)
        canvas_lbl = QLabel()
        canvas_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        canvas_lbl.setStyleSheet("background: #0e1113; border: 1px solid #262b30; border-radius: 8px;")
        canvas_lbl.setMinimumSize(300, 220)
        canvas_lbl.setScaledContents(False)
        empty = QLabel("Chon LUT va anh de xem truoc")
        empty.setObjectName("muted")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wrap_layout.addWidget(canvas_lbl, stretch=1)
        wrap_layout.addWidget(empty)
        box_layout.addWidget(wrap, stretch=1)

        box.canvas_lbl = canvas_lbl
        box.empty_lbl = empty
        box.zoom_lbl = zoom_lbl
        box.pixmap = None
        box.scale = 1.0
        box.ox = 0
        box.oy = 0
        return box

    # ---------------- Convert handlers ----------------
    def _cv_set_out_ext(self, ext: str) -> None:
        self.cv_out_ext = ext
        for btn, e in [(self.cv_seg_xmp, "xmp"), (self.cv_seg_cube, "cube"), (self.cv_seg_3dl, "3dl")]:
            btn.setChecked(e == ext)
        self.cv_fmt_xmp.setVisible(ext == "xmp")
        self.cv_fmt_3dl.setVisible(ext == "3dl")
        self.cv_fmt_cube.setVisible(ext == "cube")
        hints = {
            "xmp": "Khuyen dung: 32 cho Adobe Camera Raw",
            "cube": "Giu nguyen, hoac 11 / 17 / 32 / 33 / 64 de nang cap",
            "3dl": "Giu nguyen, hoac 17 / 32 / 33 (toi da 12-bit)",
        }
        self.cv_grid_hint.setText(hints[ext])

    def _cv_add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Chon tap tin LUT", "", "LUT (*.xmp *.cube *.3dl);;Tat tap tin (*.*)"
        )
        self._cv_add_paths(paths)

    def _cv_add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Chon thu muc chua LUT")
        if not folder:
            return
        exts = {".xmp", ".cube", ".3dl"}
        files = []
        for p in Path(folder).rglob("*"):
            if p.is_file() and p.suffix.lower() in exts:
                files.append(str(p))
        self._cv_add_paths(files)
        self._cv_log(f"Da quet thu muc: them {len(files)} tap tin LUT.")

    def _cv_add_paths(self, paths: list[str]) -> None:
        exts = {".xmp", ".cube", ".3dl"}
        added = 0
        existing = {p.lower() for p in self.convert_files}
        for p in paths:
            if Path(p).suffix.lower() not in exts:
                continue
            if p.lower() in existing:
                continue
            self.convert_files.append(p)
            existing.add(p.lower())
            added += 1
        if added:
            self._cv_render_files()

    def _cv_clear_files(self) -> None:
        self.convert_files = []
        self._cv_render_files()

    def _cv_remove_selected(self) -> None:
        items = self.cv_file_list.selectedItems()
        if not items:
            return
        # remove by name match
        names = {it.text(0) for it in items}
        self.convert_files = [p for p in self.convert_files if Path(p).name not in names]
        self._cv_render_files()

    def _cv_render_files(self) -> None:
        self.cv_file_list.clear()
        for p in self.convert_files:
            ext = Path(p).suffix.lower()
            chip = ext[1:].upper()
            item = QTreeWidgetItem([Path(p).name, chip])
            self.cv_file_list.addTopLevelItem(item)
        self.cv_summary.setText(
            f"Da chon {len(self.convert_files)} tap tin LUT" if self.convert_files else "Chua co tap tin nao"
        )
        self.btn_cv_convert.setEnabled(len(self.convert_files) > 0)
        self.btn_cv_export_lr.setEnabled(len(self.convert_files) > 0)

    def _cv_pick_out_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Chon thu muc xuat")
        if d:
            self.cv_out_dir.setText(d)

    def _cv_log(self, text: str) -> None:
        self.cv_log.append(text)

    def _cv_run_convert(self) -> None:
        if not self.convert_files:
            return
        self.btn_cv_convert.setEnabled(False)
        self.cv_log.clear()
        self._cv_log(f"Dang chuyen doi {len(self.convert_files)} tap tin sang .{self.cv_out_ext}…")
        target_size = None
        idx = self.cv_grid_combo.currentIndex()
        sizes = {1: 11, 2: 17, 3: 32, 4: 33, 5: 64}
        if idx in sizes:
            target_size = sizes[idx]
        bit_depth = 16 if self.cv_3dl_bit.currentIndex() == 1 else 12
        results, errors = [], []
        for src in self.convert_files:
            src_p = Path(src)
            out_dir = self.cv_out_dir.text().strip() or str(src_p.parent)
            dst = Path(out_dir) / (src_p.stem + ("." + self.cv_out_ext))
            if dst.resolve() == src_p.resolve():
                if target_size:
                    dst = dst.with_name(f"{src_p.stem}_{target_size}x{target_size}x{target_size}.{self.cv_out_ext}")
                else:
                    dst = dst.with_name(f"{src_p.stem}_converted.{self.cv_out_ext}")
            try:
                info = lut_convert_file(
                    src_p, dst,
                    target_size=target_size,
                    bit_depth_3dl=bit_depth,
                    cluster=self.cv_xmp_cluster.text().strip(),
                    copyright_text=self.cv_xmp_copyright.text().strip(),
                    contact_info=self.cv_xmp_contact.text().strip(),
                    supports_amount=self.cv_xmp_supports.isChecked(),
                )
                results.append(info)
            except Exception as exc:
                errors.append({"src": src, "error": str(exc)})
        for r in results:
            line = f"✔ {Path(r['src']).name} → {Path(r['dst']).name}"
            if r.get("orig_size") and r.get("out_size") and r["orig_size"] != r["out_size"]:
                line += f" ({r['orig_size']}³ → {r['out_size']}³)"
            if r.get("rgb_table"):
                line += f" | MD5={r['rgb_table']}"
            self._cv_log(line)
        for er in errors:
            self._cv_log(f"✖ {Path(er['src']).name}: {er['error']}")
        ok_n = len(results)
        err_n = len(errors)
        self._cv_log(f"Hoan tat: {ok_n} tap tin thanh cong{', ' + str(err_n) + ' loi' if err_n else ''}.")
        self.btn_cv_convert.setEnabled(True)
        self.btn_cv_export_lr.setEnabled(len(self.convert_files) > 0)
        if self.cv_auto_open.isChecked() and results:
            os.startfile(str(Path(results[-1]["dst"]).parent))

    def _cv_export_lr_profile(self) -> None:
        if not self.convert_files:
            return
        self.btn_cv_export_lr.setEnabled(False)
        self.btn_cv_convert.setEnabled(False)
        self.cv_log.clear()

        cluster = self.cv_xmp_cluster.text().strip() or "LUT Studio"
        group_folder = sanitize_filename(cluster)
        target_dir = default_lr_settings_dir() / group_folder
        target_dir.mkdir(parents=True, exist_ok=True)

        idx = self.cv_grid_combo.currentIndex()
        sizes = {1: 11, 2: 17, 3: 32, 4: 33, 5: 64}
        target_size = sizes.get(idx)

        self._cv_log(f"Đang xuất {len(self.convert_files)} LUT vào Lightroom Profile ({target_dir})…")
        results, errors = [], []
        for src in self.convert_files:
            src_p = Path(src)
            dst = target_dir / f"{sanitize_filename(src_p.stem)}.xmp"
            try:
                info = lut_convert_file(
                    src_p,
                    dst,
                    target_size=target_size,
                    cluster=cluster,
                    copyright_text=self.cv_xmp_copyright.text().strip(),
                    contact_info=self.cv_xmp_contact.text().strip(),
                    supports_amount=self.cv_xmp_supports.isChecked(),
                )
                results.append(info)
            except Exception as exc:
                errors.append({"src": src, "error": str(exc)})

        for r in results:
            self._cv_log(f"✔ {Path(r['src']).name} → {r['dst']}")
        for er in errors:
            self._cv_log(f"✖ {Path(er['src']).name}: {er['error']}")

        self.btn_cv_convert.setEnabled(len(self.convert_files) > 0)
        self.btn_cv_export_lr.setEnabled(len(self.convert_files) > 0)

        if results:
            QMessageBox.information(
                self,
                "Đã xuất LR Profile",
                f"Đã lưu {len(results)} profile vào:\n{target_dir}\n\n"
                "Lưu ý: Adobe Lightroom Classic chỉ quét danh sách Profile Browser khi khởi động "
                "(SDK không hỗ trợ làm mới danh sách Profile khi đang chạy), nên bạn cần tắt và mở lại Lightroom để thấy profile mới trong Profile Browser.",
            )

    # ---------------- Smooth handlers ----------------
    def _sm_refresh_strength(self) -> None:
        v = self.sm_strength.value()
        self.sm_strength_pct.setText(f"{v}%")
        if v >= 100:
            self.sm_strength_desc.setText("Giu nguyen")
        elif v >= 75:
            self.sm_strength_desc.setText("Muot nhe")
        elif v >= 50:
            self.sm_strength_desc.setText("Khuyen dung")
        elif v >= 25:
            self.sm_strength_desc.setText("Lam phat vuah")
        else:
            self.sm_strength_desc.setText("Lam phat manh")
        self._sm_schedule_preview()

    def _sm_pick_lut(self) -> None:
        p, _ = QFileDialog.getOpenFileName(
            self, "Chon tap tin LUT", "", "LUT (*.xmp *.cube *.3dl);;Tat tap tin (*.*)"
        )
        if p:
            self.smooth_lut_path = p
            self.sm_lut_input.setText(p)
            self._sm_refresh_lut_info()

    def _sm_pick_image(self) -> None:
        p, _ = QFileDialog.getOpenFileName(
            self, "Chon anh xem truoc", "", "Anh (*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff);;Tat tap tin (*.*)"
        )
        if p:
            self.smooth_image_path = p
            self.sm_img_input.setText(p)
            self._sm_schedule_preview()

    def _sm_use_gradient(self) -> None:
        self.smooth_image_path = None
        self.sm_img_input.setText("")
        self._sm_schedule_preview()

    def _sm_pick_out_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Chon thu muc xuat")
        if d:
            self.sm_out_dir.setText(d)

    def _sm_refresh_lut_info(self) -> None:
        p = self.smooth_lut_path.strip()
        if not p:
            self.sm_lut_info.setText("")
            self.btn_sm_smooth.setEnabled(False)
            self._sm_clear_preview()
            return
        self.sm_lut_info.setText("Dang doc thong tin LUT…")
        try:
            lut, meta = lut_load_lut(p)
            ext = Path(p).suffix.lower()
            fmt = {".xmp": "XMP", ".cube": "CUBE", ".3dl": "3DL"}.get(ext, ext)
            title = f' · “{lut.title}”' if lut.title else ""
            self.sm_lut_info.setText(
                f"Dinh dang: {fmt} · Kich thuoc: {lut.size}³{title}"
            )
            self.btn_sm_smooth.setEnabled(True)
        except Exception as exc:
            self.sm_lut_info.setText(f"✖ {exc}")
            self.btn_sm_smooth.setEnabled(False)
            self._sm_clear_preview()
            return
        self._sm_schedule_preview()

    def _sm_schedule_preview(self) -> None:
        # simple debounce via single shot
        if hasattr(self, "_sm_preview_timer"):
            self._sm_preview_timer.stop()
        from PySide6.QtCore import QTimer
        self._sm_preview_timer = QTimer(self)
        self._sm_preview_timer.setSingleShot(True)
        self._sm_preview_timer.timeout.connect(self._sm_run_preview)
        self._sm_preview_timer.start(250)

    def _sm_clear_preview(self) -> None:
        for box in (self.sm_pv_before, self.sm_pv_after):
            box.canvas_lbl.clear()
            box.empty_lbl.setVisible(True)
            box.pixmap = None
            box.scale = 1.0
            box.ox = 0
            box.oy = 0

    def _sm_run_preview(self) -> None:
        lut_path = self.smooth_lut_path.strip()
        if not lut_path:
            self._sm_clear_preview()
            return
        try:
            lut, _ = lut_load_lut(lut_path)
            from PIL import Image as PILImage
            if self.smooth_image_path:
                img = PILImage.open(self.smooth_image_path).convert("RGB")
            else:
                w, h = 900, 450
                img = PILImage.new("RGB", (w, h))
                px = img.load()
                for y in range(h):
                    for x in range(w):
                        band = int(x / w * 8)
                        r = int(255 * x / w)
                        g = int(255 * y / h)
                        b = ((band % 4) * 85)
                        px[x, y] = (r, g, b)
            strength = (100 - self.sm_strength.value()) / 100.0
            protect = self.sm_protect.isChecked()
            use_tri = self.sm_tricubic.isChecked()
            target_size = None
            idx = self.sm_size_combo.currentIndex()
            sizes = {1: 11, 2: 17, 3: 32, 4: 33, 5: 64}
            if idx in sizes:
                target_size = sizes[idx]
            before_lut = lut
            if target_size and target_size != lut.size:
                before_lut = (
                    lut_resample_lut_tricubic(lut, target_size)
                    if use_tri else lut_resample_lut(lut, target_size)
                )
            before_img = lut_apply_lut_to_image(img, before_lut)
            after_lut = lut_smooth_lut(before_lut, strength=strength, protect_edges=protect)
            after_img = lut_apply_lut_to_image(img, after_lut)
            self._sm_set_preview(self.sm_pv_before, before_img)
            self._sm_set_preview(self.sm_pv_after, after_img)
        except Exception as exc:
            self._sm_clear_preview()
            self.sm_log.append(f"✖ Xem truoc: {exc}")

    def _sm_set_preview(self, box: QFrame, img: PILImage.Image) -> None:
        from PIL import Image as PILImage
        if not isinstance(img, PILImage.Image):
            img = PILImage.fromarray(img)
        pixmap = lut_image_to_pixmap(img)
        box.pixmap = pixmap
        box.scale = 1.0
        box.ox = 0
        box.oy = 0
        self._sm_draw_preview(box)

    def _sm_draw_preview(self, box: QFrame) -> None:
        if not box.pixmap:
            return
        lbl = box.canvas_lbl
        pm = box.pixmap
        s = box.scale
        w = pm.width() * s
        h = pm.height() * s
        # center
        cx = (lbl.width() - w) / 2 + box.ox
        cy = (lbl.height() - h) / 2 + box.oy
        scaled = pm.scaled(int(w), int(h), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        lbl.setPixmap(scaled)
        lbl.setFixedSize(scaled.size())
        box.zoom_lbl.setText(f"{int(s * 100)}%")
        box.empty_lbl.setVisible(False)

    def _sm_run_smooth(self) -> None:
        lut = self.smooth_lut_path.strip()
        if not lut or not self.btn_sm_smooth.isEnabled():
            return
        self.btn_sm_smooth.setEnabled(False)
        self.sm_log.clear()
        self.sm_log.append("Dang lam muot LUT… (tricubic co the mat mot chut thoi gian)")
        try:
            strength = (100 - self.sm_strength.value()) / 100.0
            protect = self.sm_protect.isChecked()
            use_tri = self.sm_tricubic.isChecked()
            target_size = None
            idx = self.sm_size_combo.currentIndex()
            sizes = {1: 11, 2: 17, 3: 32, 4: 33, 5: 64}
            if idx in sizes:
                target_size = sizes[idx]
            bit_depth = 12
            src_p = Path(lut)
            out_dir = self.sm_out_dir.text().strip() or str(src_p.parent)
            dst = Path(out_dir) / (src_p.stem + "_smooth" + src_p.suffix.lower())
            info = lut_smooth_file(
                src_p, dst,
                strength=strength,
                protect_edges=protect,
                target_size=target_size,
                use_tricubic=use_tri,
                bit_depth_3dl=bit_depth,
            )
            self.sm_log.append(f"✔ Da tao {Path(info['dst']).name}")
            os.startfile(str(Path(info["dst"]).parent))
        except Exception as exc:
            self.sm_log.append(f"✖ {exc}")
        finally:
            self.btn_sm_smooth.setEnabled(True)
            self._sm_schedule_preview()


class ExifXmpApp(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("EXIF → Lightroom XMP Preset Tool")
        self.resize(1160, 760)
        self.setMinimumSize(960, 680)

        self.selected_image: Path | None = None
        self.exiftool_path = find_exiftool()

        self.var_name = "MAN_0446_Preset"
        self.var_group = "User Presets"
        self.var_lr_dir = str(default_lr_settings_dir())

        self.chk_wb_light = True
        self.chk_curve = True
        self.chk_hsl = True
        self.chk_detail = True
        self.chk_optics = False
        self.chk_look = True

        self._build_ui()
        self._refresh_exiftool_status()

    def _build_ui(self) -> None:
        self.setStyleSheet("""
            QMainWindow { background: #0d0f10; }
            QWidget { background: #0d0f10; color: #e6edf3; font-family: 'Segoe UI'; font-size: 10pt; }
            QLabel { color: #e6edf3; background: transparent; }
            QLabel#muted { color: #8b949e; font-size: 9pt; }
            QLabel#title { font-size: 14pt; font-weight: bold; color: #e6edf3; }
            QLabel#status { color: #82d896; font-weight: bold; font-size: 9pt; }
            QFrame#header { background: #111416; border-bottom: 1px solid #21262a; }
            QFrame#card { background: #141719; border: 1px solid #262b30; border-radius: 12px; }
            QLineEdit { background: #1a1e21; border: 1px solid #262b30; border-radius: 6px; padding: 8px; color: #e6edf3; }
            QLineEdit:focus { border: 1px solid #82d896; }
            QPushButton { background: #1a1e21; border: 1px solid #262b30; border-radius: 6px; padding: 8px 14px; color: #e6edf3; font-weight: bold; }
            QPushButton:hover { background: #23282d; border: 1px solid #3a4148; }
            QPushButton:pressed { background: #2b3137; }
            QPushButton#accent { background: #82d896; color: #0b1a0f; border: none; }
            QPushButton#accent:hover { background: #98e2a9; }
            QPushButton#accent:pressed { background: #6ec782; }
            QCheckBox { color: #e6edf3; spacing: 8px; }
            QCheckBox::indicator { width: 18px; height: 18px; border-radius: 4px; border: 1px solid #262b30; background: #1a1e21; }
            QCheckBox::indicator:checked { background: #82d896; border: 1px solid #82d896; }
            QTreeWidget { background: #0e1113; border: none; border-radius: 8px; color: #e6edf3; outline: none; }
            QTreeWidget::item { border: none; padding: 4px 6px; }
            QTreeWidget::item:selected { background: #1d3524; color: #a7f3bd; }
            QHeaderView::section { background: #141719; color: #c9d1d9; border: none; padding: 8px 10px; font-weight: bold; border-bottom: 1px solid #262b30; }
            QTabWidget::pane { border: none; background: #0e1113; border-radius: 8px; }
            QTabBar::tab { background: #141719; color: #8b949e; padding: 10px 16px; border-top-left-radius: 8px; border-top-right-radius: 8px; margin-right: 4px; font-weight: bold; }
            QTabBar::tab:selected { background: #0e1113; color: #82d896; }
            QTextEdit { background: #0e1113; border: none; border-radius: 8px; color: #c9d1d9; padding: 12px; selection-background-color: #82d896; selection-color: #0b1a0f; }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Header
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(56)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(20, 0, 20, 0)

        title = QLabel("EXIF → Lightroom XMP Preset Tool")
        title.setObjectName("title")
        header_layout.addWidget(title)
        header_layout.addStretch()

        self.lbl_status = QLabel("")
        self.lbl_status.setObjectName("status")
        header_layout.addWidget(self.lbl_status)

        btn_setup = QPushButton("⚙️  Setup Plugin")
        btn_setup.setObjectName("accent")
        btn_setup.setFixedHeight(32)
        btn_setup.clicked.connect(self.setup_plugin)
        header_layout.addWidget(btn_setup)

        # Body (inside EXIF → Lightroom Preset tab)
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(16, 16, 16, 16)
        body_layout.setSpacing(12)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left column
        left_col = QWidget()
        left_col.setFixedWidth(405)
        left_layout = QVBoxLayout(left_col)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(10)

        # Card 1: Select image
        c1 = self._make_card("1. Chọn ảnh", "RAW  /  DNG  /  JPG")
        c1_row = QHBoxLayout()
        img_box = QFrame()
        img_box.setObjectName("card")
        img_box.setFixedHeight(44)
        img_layout = QVBoxLayout(img_box)
        img_layout.setContentsMargins(12, 0, 12, 0)
        img_layout.setSpacing(0)
        self.lbl_img = QLabel("Chưa chọn ảnh...")
        self.lbl_img.setObjectName("muted")
        img_layout.addWidget(self.lbl_img)
        c1_row.addWidget(img_box, stretch=1)
        btn_pick = QPushButton("Chọn ảnh...")
        btn_pick.setObjectName("accent")
        btn_pick.clicked.connect(self.pick_image)
        c1_row.addWidget(btn_pick)
        c1.layout().addLayout(c1_row)
        left_layout.addWidget(c1)

        # Card 2: Preset settings
        c2 = self._make_card("2. Cài đặt Preset XMP")

        self.edit_name = QLineEdit(self.var_name)
        self.edit_group = QLineEdit(self.var_group)

        lbl_name = QLabel("Tên Preset:")
        lbl_name.setObjectName("muted")
        lbl_group = QLabel("Nhóm (Group):")
        lbl_group.setObjectName("muted")

        row_name = QHBoxLayout()
        row_name.addWidget(lbl_name)
        row_name.addWidget(self.edit_name, stretch=1)
        c2.layout().addLayout(row_name)

        row_group = QHBoxLayout()
        row_group.addWidget(lbl_group)
        row_group.addWidget(self.edit_group, stretch=1)
        c2.layout().addLayout(row_group)

        sep = QFrame()
        sep.setObjectName("card")
        sep.setFixedHeight(1)
        sep.setStyleSheet("background: #262b30; border: none; border-radius: 0;")
        c2.layout().addWidget(sep)

        lbl_opts = QLabel("Nhóm thông số xuất")
        lbl_opts.setObjectName("muted")
        c2.layout().addWidget(lbl_opts)

        opts_grid = QGridLayoutHelper()
        self.chk_wb_light_ui = QCheckBox("WB & Light")
        self.chk_wb_light_ui.setChecked(self.chk_wb_light)
        self.chk_curve_ui = QCheckBox("Tone Curve")
        self.chk_curve_ui.setChecked(self.chk_curve)
        self.chk_hsl_ui = QCheckBox("HSL / Color Grade")
        self.chk_hsl_ui.setChecked(self.chk_hsl)
        self.chk_detail_ui = QCheckBox("Detail / NR")
        self.chk_detail_ui.setChecked(self.chk_detail)
        self.chk_look_ui = QCheckBox("Look / Profile")
        self.chk_look_ui.setChecked(self.chk_look)
        self.chk_optics_ui = QCheckBox("Vignette / Grain")
        self.chk_optics_ui.setChecked(self.chk_optics)

        chk_items = [
            (self.chk_wb_light_ui, 0, 0),
            (self.chk_curve_ui, 0, 1),
            (self.chk_hsl_ui, 1, 0),
            (self.chk_detail_ui, 1, 1),
            (self.chk_look_ui, 2, 0),
            (self.chk_optics_ui, 2, 1),
        ]
        for widget, r, c in chk_items:
            opts_grid.addWidget(widget, r, c)
        c2.layout().addLayout(opts_grid)
        left_layout.addWidget(c2)

        # Card 3: LR directory
        c3 = self._make_card("3. Thư mục Preset Lightroom / Camera Raw")
        lbl_lr_dir = QLabel("Thư mục:")
        lbl_lr_dir.setObjectName("muted")
        row_lr_dir = QHBoxLayout()
        row_lr_dir.addWidget(lbl_lr_dir)
        self.edit_lr_dir = QLineEdit(self.var_lr_dir)
        self.edit_lr_dir.setFixedHeight(36)
        row_lr_dir.addWidget(self.edit_lr_dir, stretch=1)
        c3.layout().addLayout(row_lr_dir)

        dir_btns = QHBoxLayout()
        btn_lr_browse = QPushButton("Đổi thư mục...")
        btn_lr_browse.clicked.connect(self.pick_lr_dir)
        btn_lr_open = QPushButton("Mở thư mục")
        btn_lr_open.clicked.connect(self.open_lr_dir)
        dir_btns.addWidget(btn_lr_browse)
        dir_btns.addWidget(btn_lr_open)
        c3.layout().addLayout(dir_btns)
        left_layout.addWidget(c3)

        # Card 4: Actions
        c4 = self._make_card("4. Hành động", pady_bottom=0)
        act_grid = QGridLayoutHelper()
        self.btn_save_xmp = QPushButton("Lưu XMP")
        self.btn_save_xmp.setObjectName("accent")
        self.btn_save_xmp.clicked.connect(self.save_beside_image)

        self.btn_save_rev = QPushButton("Lưu XMP Đảo Ngược")
        self.btn_save_rev.clicked.connect(self.save_reversed_beside_image)

        self.btn_export_lr = QPushButton("Xuất Preset Lightroom")
        self.btn_export_lr.setObjectName("accent")
        self.btn_export_lr.clicked.connect(self.save_to_lightroom)

        self.btn_export_profile = QPushButton("Xuất Profile Lightroom")
        self.btn_export_profile.clicked.connect(self.save_profile_to_lightroom)

        self.btn_open_lr = QPushButton("⚡  Open Lightroom")
        self.btn_open_lr.clicked.connect(self.open_in_lightroom)

        act_grid.addWidget(self.btn_save_xmp, 0, 0)
        act_grid.addWidget(self.btn_save_rev, 0, 1)
        act_grid.addWidget(self.btn_export_lr, 1, 0)
        act_grid.addWidget(self.btn_export_profile, 1, 1)
        act_grid.addWidget(self.btn_open_lr, 2, 0, 1, 2)
        c4.layout().addLayout(act_grid)
        left_layout.addWidget(c4)

        left_layout.addStretch()

        splitter.addWidget(left_col)

        # Right column
        right_col = QWidget()
        right_col.setObjectName("card")
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(12, 8, 12, 8)
        right_layout.setSpacing(8)

        self.lbl_data_count = QLabel("Chưa có dữ liệu. Hãy chọn ảnh để đọc thông số.")
        self.lbl_data_count.setObjectName("muted")

        # Inner tabs inside the EXIF → Lightroom Preset tab
        self.inner_nb = QTabWidget()
        self.inner_nb.setTabPosition(QTabWidget.TabPosition.North)

        # Tab data
        self.tab_data = QWidget()
        self.tab_data.setObjectName("card")
        data_layout = QVBoxLayout(self.tab_data)
        data_layout.setContentsMargins(0, 0, 0, 0)
        data_layout.setSpacing(0)

        self.stack = QStackedWidget()

        # Tree page
        self.tree_data = QTreeWidget()
        self.tree_data.setColumnCount(3)
        self.tree_data.setHeaderLabels(["Nhóm", "Thông số (CRS)", "Giá trị"])
        self.tree_data.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tree_data.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.tree_data.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.tree_data.setColumnWidth(0, 155)
        self.tree_data.setColumnWidth(1, 230)
        self.tree_data.setAlternatingRowColors(False)
        self.tree_data.setRootIsDecorated(False)
        self.tree_data.setSelectionMode(QTreeWidget.SelectionMode.NoSelection)

        self.stack.addWidget(self.tree_data)

        # Empty overlay page
        self.empty_overlay = QWidget()
        self.empty_overlay.setObjectName("card")
        empty_layout = QVBoxLayout(self.empty_overlay)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(10)

        icon_lbl = QLabel("▣")
        icon_lbl.setStyleSheet("color: #8b949e; font-size: 24px; font-family: 'Segoe UI Symbol';")
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(icon_lbl)

        lbl_empty1 = QLabel("Chưa có dữ liệu. Hãy chọn ảnh để đọc thông số.")
        lbl_empty1.setStyleSheet("color: #e6edf3; font-size: 11pt; font-weight: bold;")
        lbl_empty1.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(lbl_empty1)

        lbl_empty2 = QLabel("Nhấn nút Chọn ảnh... ở cột bên trái để trích xuất thông số Camera Raw (CRS) bằng ExifTool.")
        lbl_empty2.setObjectName("muted")
        lbl_empty2.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty2.setWordWrap(True)
        empty_layout.addWidget(lbl_empty2)

        self.stack.addWidget(self.empty_overlay)
        self.stack.setCurrentWidget(self.empty_overlay)

        data_layout.addWidget(self.stack)
        self.inner_nb.addTab(self.tab_data, "Thông số XMP")

        # Tab log
        self.tab_log = QWidget()
        self.tab_log.setObjectName("card")
        log_layout = QVBoxLayout(self.tab_log)
        log_layout.setContentsMargins(0, 0, 0, 0)

        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setFixedHeight(200)
        log_layout.addWidget(self.txt_log)

        self.inner_nb.addTab(self.tab_log, "Log / Tóm tắt")

        # Tab LUT Studio moved to top-level main_nb below

        # Build EXIF → Lightroom Preset right panel (count label + inner tabs)
        exif_tab = QWidget()
        exif_tab.setObjectName("card")
        exif_layout = QVBoxLayout(exif_tab)
        exif_layout.setContentsMargins(0, 0, 0, 0)
        exif_layout.setSpacing(8)
        exif_layout.addWidget(self.lbl_data_count)
        exif_layout.addWidget(self.inner_nb)

        # Only one content area in right_col: Thông số XMP & Log
        right_layout.addWidget(exif_tab, stretch=1)

        splitter.addWidget(right_col)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)

        body_layout.addWidget(splitter)

        # Main top-level tabs: EXIF → Lightroom Preset | LUT Studio
        exif_page = QWidget()
        exif_page_layout = QVBoxLayout(exif_page)
        exif_page_layout.setContentsMargins(0, 0, 0, 0)
        exif_page_layout.setSpacing(0)
        exif_page_layout.addWidget(header)
        exif_page_layout.addWidget(body, stretch=1)

        self.main_nb = QTabWidget()
        self.main_nb.setTabPosition(QTabWidget.TabPosition.North)
        self.main_nb.setDocumentMode(True)
        self.main_nb.addTab(exif_page, "EXIF → Lightroom Preset")

        self.tab_lut_studio = LutStudioTab()
        self.main_nb.addTab(self.tab_lut_studio, "LUT Studio")

        main_wrap = QWidget()
        main_wrap_layout = QVBoxLayout(main_wrap)
        main_wrap_layout.setContentsMargins(12, 10, 12, 12)
        main_wrap_layout.setSpacing(0)
        main_wrap_layout.addWidget(self.main_nb)
        root_layout.addWidget(main_wrap)

    def _make_card(self, title: str, subtitle: str | None = None, pady_bottom: int = 10) -> QFrame:
        outer = QFrame()
        outer.setObjectName("card")
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(14, 12, 14, 12)
        outer_layout.setSpacing(8)

        header_row = QHBoxLayout()
        lbl_title = QLabel(title)
        lbl_title.setStyleSheet("font-size: 10pt; font-weight: bold; color: #e6edf3;")
        header_row.addWidget(lbl_title)
        if subtitle:
            lbl_sub = QLabel(subtitle)
            lbl_sub.setObjectName("muted")
            header_row.addStretch()
            header_row.addWidget(lbl_sub)
        outer_layout.addLayout(header_row)

        return outer

    def _refresh_exiftool_status(self) -> None:
        if self.exiftool_path:
            self.lbl_status.setText(f"●  ExifTool: OK ({Path(self.exiftool_path).name})")
            self.lbl_status.setStyleSheet("color: #82d896; font-weight: bold; font-size: 9pt;")
        else:
            self.lbl_status.setText("●  Thiếu exiftool.exe!")
            self.lbl_status.setStyleSheet("color: #f87171; font-weight: bold; font-size: 9pt;")

    def pick_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Chọn ảnh có EXIF/XMP",
            "",
            "Ảnh & XMP (*.jpg *.jpeg *.tif *.tiff *.nef *.arw *.dng *.xmp);;Tất cả file (*.*)",
        )
        if not path:
            return
        self.selected_image = Path(path)
        self.lbl_img.setText(self.selected_image.name)
        self.lbl_img.setStyleSheet("color: #e6edf3; font-size: 9pt;")
        self.var_name = f"{self.selected_image.stem}_Preset"
        self.edit_name.setText(self.var_name)
        info = inspect_metadata_summary(self.selected_image, self.exiftool_path or "")
        self._log(f"Đã chọn: {self.selected_image}\nEXIF: {info}")
        self.read_data(silent_error=True)

    def read_data(self, silent_error: bool = False) -> None:
        try:
            raw_xmp = extract_xmp_raw(self.selected_image, self.exiftool_path or "")
            rows = parse_crs_details(raw_xmp)
            self.tree_data.clear()
            for grp, key, val in rows:
                item = QTreeWidgetItem([grp, key, val])
                self.tree_data.addTopLevelItem(item)
            if rows:
                self.stack.setCurrentWidget(self.tree_data)
            self.lbl_data_count.setText(f"Đã đọc {len(rows)} thông số CRS từ dữ liệu XMP.")
            self.lbl_data_count.setStyleSheet("color: #82d896; font-weight: bold; font-size: 9pt;")
            self.inner_nb.setCurrentWidget(self.tab_data)
            self._log(f"[READ DATA] Đọc thành công {len(rows)} thông số CRS.")
        except Exception as exc:
            self.lbl_data_count.setText(f"Lỗi đọc dữ liệu: {exc}")
            self.lbl_data_count.setStyleSheet("color: #f87171; font-weight: bold; font-size: 9pt;")
            self._log(f"[READ DATA LỖI] {exc}")
            if not silent_error:
                QMessageBox.critical(self, "Lỗi Read Data", str(exc))

    def pick_lr_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self,
            "Chọn thư mục Settings của Camera Raw / Lightroom",
            self.var_lr_dir,
        )
        if folder:
            self.var_lr_dir = folder
            self.edit_lr_dir.setText(folder)

    def open_lr_dir(self) -> None:
        target = Path(self.var_lr_dir.strip() or str(default_lr_settings_dir()))
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(target)

    def setup_plugin(self) -> None:
        try:
            plugin_dir = ensure_lr_sync_plugin()
            QMessageBox.information(
                self,
                "Thành công",
                f"Đã cài đặt plugin ExifXmpSync vào Lightroom:\n{plugin_dir}",
            )
            self._log(f"[SETUP PLUGIN] Đã cài đặt: {plugin_dir}")
        except Exception as exc:
            self._log(f"[LỖI SETUP PLUGIN] {exc}")
            QMessageBox.critical(self, "Lỗi cài đặt plugin", str(exc))

    def _enabled_groups(self) -> set[str]:
        groups = set()
        if self.chk_wb_light_ui.isChecked():
            groups.add("wb_light")
        if self.chk_curve_ui.isChecked():
            groups.add("curve")
        if self.chk_hsl_ui.isChecked():
            groups.add("hsl")
        if self.chk_detail_ui.isChecked():
            groups.add("detail")
        if self.chk_optics_ui.isChecked():
            groups.add("optics")
        return groups

    def _generate_xmp(self, invert: bool = False, as_profile: bool = False) -> tuple[str, dict[str, str]]:
        raw_xmp = extract_xmp_raw(self.selected_image, self.exiftool_path or "")
        default_stem = self.selected_image.stem if self.selected_image else "Custom_Preset"
        preset_name = self.edit_name.text().strip() or default_stem
        if invert and not preset_name.endswith("_Reversed"):
            preset_name = f"{preset_name}_Reversed"
        group_name = self.edit_group.text().strip() or "User Presets"
        return build_preset_xmp(
            raw_xmp=raw_xmp,
            preset_name=preset_name,
            group_name=group_name,
            enabled_groups=self._enabled_groups(),
            include_look=self.chk_look_ui.isChecked(),
            invert=invert,
            as_profile=as_profile,
        )

    def save_beside_image(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp(invert=False)
            fname = sanitize_filename(self.edit_name.text()) + ".xmp"
            if self.selected_image is not None:
                out_path = self.selected_image.parent / fname
            else:
                out_path = Path(__file__).resolve().parent / fname
            out_path.write_text(xmp_content, encoding="utf-8")
            self._log(f"[SAVE XMP] Đã lưu: {out_path}\nTóm tắt: {summary}")
            QMessageBox.information(self, "Thành công", f"Đã lưu file XMP:\n{out_path}")
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            QMessageBox.critical(self, "Lỗi", str(exc))

    def save_reversed_beside_image(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp(invert=True)
            base_name = sanitize_filename(self.edit_name.text())
            rev_name = base_name if base_name.endswith("_Reversed") else f"{base_name}_Reversed"
            fname = rev_name + ".xmp"
            if self.selected_image is not None:
                out_path = self.selected_image.parent / fname
            else:
                out_path = Path(__file__).resolve().parent / fname
            out_path.write_text(xmp_content, encoding="utf-8")

            count, pending_path, lr_exe = self._send_to_lightroom(preset_name=rev_name, invert=True)
            self._log(
                f"[SAVE REVERSED XMP] Đã lưu: {out_path}\n"
                f"Đã gửi {count} thông số đảo ngược sang Lightroom Develop ({pending_path})\n"
                f"Tóm tắt: {summary}"
            )
            msg = f"Đã lưu file XMP đảo ngược:\n{out_path}\n\nĐã gửi {count} thông số sang tab Develop của Lightroom."
            if not lr_exe:
                msg += "\n(Lưu ý: không tìm thấy Lightroom.exe để tự mở.)"
            QMessageBox.information(self, "Thành công", msg)
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            QMessageBox.critical(self, "Lỗi", str(exc))

    def save_to_lightroom(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp()
            base_dir = Path(self.edit_lr_dir.text().strip() or str(default_lr_settings_dir()))
            group_folder = sanitize_filename(self.edit_group.text())
            fname = sanitize_filename(self.edit_name.text()) + ".xmp"

            target_dir = base_dir / group_folder
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = target_dir / fname
            out_path.write_text(xmp_content, encoding="utf-8")

            self._log(f"[SAVE TO LR] Đã lưu vào Lightroom/ACR: {out_path}\nTóm tắt: {summary}")
            QMessageBox.information(self, "Thành công", f"Đã lưu Preset vào Lightroom:\n{out_path}")
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            QMessageBox.critical(self, "Lỗi", str(exc))

    def save_profile_to_lightroom(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp(as_profile=True)
            base_dir = Path(self.edit_lr_dir.text().strip() or str(default_lr_settings_dir()))
            group_folder = sanitize_filename(self.edit_group.text())
            fname = sanitize_filename(self.edit_name.text()) + "_Profile.xmp"

            target_dir = base_dir / group_folder
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = target_dir / fname
            out_path.write_text(xmp_content, encoding="utf-8")

            self._log(f"[SAVE PROFILE TO LR] Đã lưu Profile vào Lightroom/ACR: {out_path}\nTóm tắt: {summary}")
            QMessageBox.information(
                self,
                "Thành công",
                f"Đã lưu Profile vào Lightroom (khởi động lại Lightroom nếu chưa thấy trong Profile Browser):\n{out_path}",
            )
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            QMessageBox.critical(self, "Lỗi", str(exc))

    def _send_to_lightroom(self, preset_name: str, invert: bool = False) -> tuple[int, Path, str | None]:
        raw_xmp = extract_xmp_raw(self.selected_image, self.exiftool_path or "")
        lua_content, count = build_lua_develop_settings(
            raw_xmp=raw_xmp,
            preset_name=preset_name,
            enabled_groups=self._enabled_groups(),
            include_look=self.chk_look_ui.isChecked(),
            invert=invert,
        )
        plugin_dir = ensure_lr_sync_plugin()
        pending_path = plugin_dir / "pending_apply.lua"
        pending_path.write_text(lua_content, encoding="utf-8")

        lr_exe = find_lightroom_exe()
        if lr_exe:
            subprocess.Popen([lr_exe])
        return count, pending_path, lr_exe

    def open_in_lightroom(self) -> None:
        try:
            default_stem = self.selected_image.stem if self.selected_image else "ExifXmpSync"
            preset_name = self.edit_name.text().strip() or default_stem
            count, pending_path, lr_exe = self._send_to_lightroom(preset_name=preset_name, invert=False)
            self._log(f"[OPEN LIGHTROOM] Đã gửi {count} thông số tới {pending_path} (LR: {lr_exe or 'không tìm thấy Lightroom.exe'})")
            if not lr_exe:
                QMessageBox.warning(
                    self,
                    "Đã ghi thông số",
                    f"Đã gửi {count} thông số vào plugin Lightroom ({pending_path}), nhưng không tìm thấy Lightroom.exe để tự mở.",
                )
        except Exception as exc:
            self._log(f"[LỖI OPEN LR] {exc}")
            QMessageBox.critical(self, "Lỗi", str(exc))

    def _log(self, msg: str) -> None:
        self.txt_log.append(msg + "\n" + "-" * 50 + "\n")
        cursor = self.txt_log.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.txt_log.setTextCursor(cursor)


class QGridLayoutHelper(QGridLayout):
    """QGridLayout with equal column stretch."""
    def __init__(self):
        super().__init__()
        self.setHorizontalSpacing(10)
        self.setVerticalSpacing(6)
        self.setColumnStretch(0, 1)
        self.setColumnStretch(1, 1)


if __name__ == "__main__":
    app = QApplication([])
    font = QFont("Segoe UI", 10)
    app.setFont(font)
    window = ExifXmpApp()
    window.show()
    app.exec()