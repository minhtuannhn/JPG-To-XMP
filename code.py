import os
import re
import shutil
import subprocess
import tkinter as tk
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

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
    """Chuyển đổi thông số crs:* thành bảng Lua cho Lightroom Classic SDK (addDevelopPresetForPlugin)."""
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

    # 1. Lấy raw XMP packet từ ảnh bằng -b -xmp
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
    """Đảo ngược giá trị một thẻ crs:* để triệt tiêu chỉnh sửa. Trả về None nếu nên bỏ qua."""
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
        # Nếu là thang tương đối (-100..100) trên JPG thì đảo dấu; nếu là độ Kelvin (>150) thì bỏ qua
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
    """Đảo ngược Tone Curve bằng cách hoán đổi (x, y) -> (y, x) và sắp xếp theo x tăng dần."""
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
    # Kiểm tra hsl trước wb_light/detail để SaturationAdjustment* và LuminanceAdjustment* vào đúng nhóm HSL
    for grp in ("hsl", "curve", "wb_light", "detail", "optics"):
        if key.startswith(PREFIX_MAP[grp]):
            return GROUP_LABELS[grp]
    return None


def parse_crs_details(raw_xmp: str) -> list[tuple[str, str, str]]:
    """Đọc toàn bộ thông số crs:* thuộc các nhóm chính từ XMP thô để hiển thị trên UI."""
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


class ExifXmpApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("EXIF -> Lightroom XMP Preset Tool")
        self.geometry("900x760")
        self.minsize(760, 620)

        self.selected_image: Path | None = None
        self.exiftool_path = find_exiftool()

        self.var_name = tk.StringVar(value="MAN_0446_Preset")
        self.var_group = tk.StringVar(value="User Presets")
        self.var_lr_dir = tk.StringVar(value=str(default_lr_settings_dir()))

        self.chk_wb_light = tk.BooleanVar(value=True)
        self.chk_curve = tk.BooleanVar(value=True)
        self.chk_hsl = tk.BooleanVar(value=True)
        self.chk_detail = tk.BooleanVar(value=True)
        self.chk_optics = tk.BooleanVar(value=False)
        self.chk_look = tk.BooleanVar(value=True)

        self._build_ui()
        self._refresh_exiftool_status()

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 5}

        # 1. Chọn ảnh
        frm_img = ttk.LabelFrame(self, text="1. Chọn ảnh")
        frm_img.pack(fill="x", **pad)

        self.lbl_img = ttk.Label(frm_img, text="Chưa chọn ảnh...", foreground="#555")
        self.lbl_img.pack(side="left", fill="x", expand=True, padx=8, pady=6)

        ttk.Button(frm_img, text="Chọn ảnh...", command=self.pick_image).pack(side="right", padx=8, pady=6)

        # 2. Cài đặt tên, nhóm & thành phần
        frm_cfg = ttk.LabelFrame(self, text="2. Cài đặt Preset XMP")
        frm_cfg.pack(fill="x", **pad)

        ttk.Label(frm_cfg, text="Tên Preset:").grid(row=0, column=0, sticky="w", padx=8, pady=5)
        ttk.Entry(frm_cfg, textvariable=self.var_name, width=32).grid(row=0, column=1, sticky="ew", padx=4, pady=5)

        ttk.Label(frm_cfg, text="Nhóm (Group):").grid(row=0, column=2, sticky="w", padx=8, pady=5)
        ttk.Entry(frm_cfg, textvariable=self.var_group, width=28).grid(row=0, column=3, sticky="ew", padx=8, pady=5)

        frm_cfg.columnconfigure(1, weight=1)
        frm_cfg.columnconfigure(3, weight=1)

        frm_opts = ttk.Frame(frm_cfg)
        frm_opts.grid(row=1, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 6))
        ttk.Checkbutton(frm_opts, text="WB & Light", variable=self.chk_wb_light).pack(side="left", padx=6)
        ttk.Checkbutton(frm_opts, text="Tone Curve", variable=self.chk_curve).pack(side="left", padx=6)
        ttk.Checkbutton(frm_opts, text="HSL / Color Grade", variable=self.chk_hsl).pack(side="left", padx=6)
        ttk.Checkbutton(frm_opts, text="Detail / NR", variable=self.chk_detail).pack(side="left", padx=6)
        ttk.Checkbutton(frm_opts, text="Look / Profile", variable=self.chk_look).pack(side="left", padx=6)
        ttk.Checkbutton(frm_opts, text="Vignette / Grain", variable=self.chk_optics).pack(side="left", padx=6)

        # 3. Thư mục Lightroom / Camera Raw
        frm_lr = ttk.LabelFrame(self, text="3. Thư mục Preset Lightroom / Camera Raw")
        frm_lr.pack(fill="x", **pad)

        ttk.Entry(frm_lr, textvariable=self.var_lr_dir).pack(side="left", fill="x", expand=True, padx=8, pady=6)
        ttk.Button(frm_lr, text="Mở thư mục", command=self.open_lr_dir).pack(side="right", padx=(0, 8), pady=6)
        ttk.Button(frm_lr, text="Đổi thư mục...", command=self.pick_lr_dir).pack(side="right", padx=4, pady=6)

        # Nút hành động chính
        frm_act = ttk.Frame(self)
        frm_act.pack(fill="x", padx=10, pady=4)

        ttk.Button(frm_act, text="Lưu XMP", command=self.save_beside_image).pack(side="left", padx=(0, 6))
        ttk.Button(frm_act, text="Lưu XMP Đảo Ngược", command=self.save_reversed_beside_image).pack(side="left", padx=(0, 6))
        ttk.Button(frm_act, text="Xuất Preset Lightroom", command=self.save_to_lightroom).pack(side="left", padx=(0, 6))
        ttk.Button(frm_act, text="Xuất Profile Lightroom", command=self.save_profile_to_lightroom).pack(side="left", padx=(0, 6))
        ttk.Button(frm_act, text="Open Lightroom", command=self.open_in_lightroom).pack(side="left", padx=2)

        self.lbl_status = ttk.Label(frm_act, text="", foreground="#2b6cb0")
        self.lbl_status.pack(side="right", padx=6)

        # 4. Notebook: Thông số (Read Data) / Log
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, **pad)

        # Tab 1: Thông số chi tiết (Read Data)
        self.tab_data = ttk.Frame(self.nb)
        self.nb.add(self.tab_data, text="Thông số XMP")

        frm_data_bar = ttk.Frame(self.tab_data)
        frm_data_bar.pack(fill="x", padx=6, pady=(6, 2))
        self.lbl_data_count = ttk.Label(frm_data_bar, text="Chưa có dữ liệu. Hãy chọn ảnh để đọc thông số.", foreground="#555")
        self.lbl_data_count.pack(side="left")

        frm_tree = ttk.Frame(self.tab_data)
        frm_tree.pack(fill="both", expand=True, padx=6, pady=6)

        self.tree_data = ttk.Treeview(frm_tree, columns=("group", "key", "value"), show="headings", height=12)
        self.tree_data.heading("group", text="Nhóm")
        self.tree_data.heading("key", text="Thông số (CRS)")
        self.tree_data.heading("value", text="Giá trị")
        self.tree_data.column("group", width=140, anchor="w", stretch=False)
        self.tree_data.column("key", width=230, anchor="w", stretch=False)
        self.tree_data.column("value", width=460, anchor="w", stretch=True)

        scroll_y = ttk.Scrollbar(frm_tree, orient="vertical", command=self.tree_data.yview)
        self.tree_data.configure(yscrollcommand=scroll_y.set)
        self.tree_data.pack(side="left", fill="both", expand=True)
        scroll_y.pack(side="right", fill="y")

        # Tab 2: Log / Tóm tắt
        self.tab_log = ttk.Frame(self.nb)
        self.nb.add(self.tab_log, text="Log / Tóm tắt")

        self.txt_log = tk.Text(self.tab_log, height=10, wrap="word", font=("Consolas", 9))
        self.txt_log.pack(fill="both", expand=True, padx=6, pady=6)

    def _refresh_exiftool_status(self) -> None:
        if self.exiftool_path:
            self.lbl_status.config(text=f"ExifTool: OK ({Path(self.exiftool_path).name})", foreground="#1f7a1f")
        else:
            self.lbl_status.config(text="Thiếu exiftool.exe!", foreground="#b00020")

    def pick_image(self) -> None:
        path = filedialog.askopenfilename(
            title="Chọn ảnh có EXIF/XMP",
            filetypes=[
                ("Ảnh & XMP", "*.jpg *.jpeg *.tif *.tiff *.nef *.arw *.dng *.xmp"),
                ("Tất cả file", "*.*"),
            ],
        )
        if not path:
            return
        self.selected_image = Path(path)
        self.lbl_img.config(text=str(self.selected_image), foreground="#111")
        self.var_name.set(f"{self.selected_image.stem}_Preset")
        info = inspect_metadata_summary(self.selected_image, self.exiftool_path or "")
        self._log(f"Đã chọn: {self.selected_image}\nEXIF: {info}")
        self.read_data(silent_error=True)

    def read_data(self, silent_error: bool = False) -> None:
        try:
            raw_xmp = extract_xmp_raw(self.selected_image, self.exiftool_path or "")
            rows = parse_crs_details(raw_xmp)
            for item in self.tree_data.get_children():
                self.tree_data.delete(item)
            for grp, key, val in rows:
                self.tree_data.insert("", "end", values=(grp, key, val))
            self.lbl_data_count.config(text=f"Đã đọc {len(rows)} thông số CRS từ dữ liệu XMP.", foreground="#1f7a1f")
            self.nb.select(self.tab_data)
            self._log(f"[READ DATA] Đọc thành công {len(rows)} thông số CRS.")
        except Exception as exc:
            self.lbl_data_count.config(text=f"Lỗi đọc dữ liệu: {exc}", foreground="#b00020")
            self._log(f"[READ DATA LỖI] {exc}")
            if not silent_error:
                messagebox.showerror("Lỗi Read Data", str(exc))

    def pick_lr_dir(self) -> None:
        folder = filedialog.askdirectory(
            title="Chọn thư mục Settings của Camera Raw / Lightroom",
            initialdir=self.var_lr_dir.get(),
        )
        if folder:
            self.var_lr_dir.set(folder)

    def open_lr_dir(self) -> None:
        target = Path(self.var_lr_dir.get().strip() or str(default_lr_settings_dir()))
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(target)  # Windows

    def _enabled_groups(self) -> set[str]:
        groups = set()
        if self.chk_wb_light.get():
            groups.add("wb_light")
        if self.chk_curve.get():
            groups.add("curve")
        if self.chk_hsl.get():
            groups.add("hsl")
        if self.chk_detail.get():
            groups.add("detail")
        if self.chk_optics.get():
            groups.add("optics")
        return groups

    def _generate_xmp(self, invert: bool = False, as_profile: bool = False) -> tuple[str, dict[str, str]]:
        raw_xmp = extract_xmp_raw(self.selected_image, self.exiftool_path or "")
        default_stem = self.selected_image.stem if self.selected_image else "Custom_Preset"
        preset_name = self.var_name.get().strip() or default_stem
        if invert and not preset_name.endswith("_Reversed"):
            preset_name = f"{preset_name}_Reversed"
        group_name = self.var_group.get().strip() or "User Presets"
        return build_preset_xmp(
            raw_xmp=raw_xmp,
            preset_name=preset_name,
            group_name=group_name,
            enabled_groups=self._enabled_groups(),
            include_look=self.chk_look.get(),
            invert=invert,
            as_profile=as_profile,
        )

    def save_beside_image(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp(invert=False)
            fname = sanitize_filename(self.var_name.get()) + ".xmp"
            if self.selected_image is not None:
                out_path = self.selected_image.parent / fname
            else:
                out_path = Path(__file__).resolve().parent / fname
            out_path.write_text(xmp_content, encoding="utf-8")
            self._log(f"[SAVE XMP] Đã lưu: {out_path}\nTóm tắt: {summary}")
            messagebox.showinfo("Thành công", f"Đã lưu file XMP:\n{out_path}")
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            messagebox.showerror("Lỗi", str(exc))

    def save_reversed_beside_image(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp(invert=True)
            base_name = sanitize_filename(self.var_name.get())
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
            messagebox.showinfo("Thành công", msg)
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            messagebox.showerror("Lỗi", str(exc))

    def save_to_lightroom(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp()
            base_dir = Path(self.var_lr_dir.get().strip() or str(default_lr_settings_dir()))
            group_folder = sanitize_filename(self.var_group.get())
            fname = sanitize_filename(self.var_name.get()) + ".xmp"

            target_dir = base_dir / group_folder
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = target_dir / fname
            out_path.write_text(xmp_content, encoding="utf-8")

            self._log(f"[SAVE TO LR] Đã lưu vào Lightroom/ACR: {out_path}\nTóm tắt: {summary}")
            messagebox.showinfo("Thành công", f"Đã lưu Preset vào Lightroom:\n{out_path}")
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            messagebox.showerror("Lỗi", str(exc))

    def save_profile_to_lightroom(self) -> None:
        try:
            xmp_content, summary = self._generate_xmp(as_profile=True)
            base_dir = Path(self.var_lr_dir.get().strip() or str(default_lr_settings_dir()))
            group_folder = sanitize_filename(self.var_group.get())
            fname = sanitize_filename(self.var_name.get()) + "_Profile.xmp"

            target_dir = base_dir / group_folder
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = target_dir / fname
            out_path.write_text(xmp_content, encoding="utf-8")

            self._log(f"[SAVE PROFILE TO LR] Đã lưu Profile vào Lightroom/ACR: {out_path}\nTóm tắt: {summary}")
            messagebox.showinfo(
                "Thành công",
                f"Đã lưu Profile vào Lightroom (khởi động lại Lightroom nếu chưa thấy trong Profile Browser):\n{out_path}",
            )
        except Exception as exc:
            self._log(f"[LỖI] {exc}")
            messagebox.showerror("Lỗi", str(exc))

    def _send_to_lightroom(self, preset_name: str, invert: bool = False) -> tuple[int, Path, str | None]:
        raw_xmp = extract_xmp_raw(self.selected_image, self.exiftool_path or "")
        lua_content, count = build_lua_develop_settings(
            raw_xmp=raw_xmp,
            preset_name=preset_name,
            enabled_groups=self._enabled_groups(),
            include_look=self.chk_look.get(),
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
            preset_name = self.var_name.get().strip() or default_stem
            count, pending_path, lr_exe = self._send_to_lightroom(preset_name=preset_name, invert=False)
            self._log(f"[OPEN LIGHTROOM] Đã gửi {count} thông số tới {pending_path} (LR: {lr_exe or 'không tìm thấy Lightroom.exe'})")
            if not lr_exe:
                messagebox.showwarning(
                    "Đã ghi thông số",
                    f"Đã gửi {count} thông số vào plugin Lightroom ({pending_path}), nhưng không tìm thấy Lightroom.exe để tự mở.",
                )
        except Exception as exc:
            self._log(f"[LỖI OPEN LR] {exc}")
            messagebox.showerror("Lỗi", str(exc))

    def _log(self, msg: str) -> None:
        self.txt_log.insert("end", msg + "\n" + "-" * 50 + "\n")
        self.txt_log.see("end")


if __name__ == "__main__":
    ExifXmpApp().mainloop()