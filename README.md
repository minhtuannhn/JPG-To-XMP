# EXIF → Lightroom XMP Preset Tool & LUT Studio

Công cụ desktop trên Windows giúp trích xuất thông số chỉnh màu Camera Raw (`crs:*`) từ ảnh (`JPG`, `RAW/NEF/ARW/DNG`, `XMP`), xuất thành **Develop Preset** / **Profile (`.xmp`)** cho Adobe Lightroom Classic & Camera Raw, đồng bộ trực tiếp sang tab **Develop** của Lightroom Classic, và chuyển đổi / làm mượt **3D LUT** trong **LUT Studio**.

Tác giả: [minhtuannhn](https://github.com/minhtuannhn)

---

## Giao diện ứng dụng

### 1. Tab `EXIF → Lightroom Preset`
![Giao diện EXIF → Lightroom Preset](docs/exif-lightroom-preset.png)

### 2. Tab `LUT Studio`
![Giao diện LUT Studio](docs/lut-studio.png)

---

## Tính năng chính

### Tab `EXIF → Lightroom Preset`
- **Đọc tự động EXIF / XMP (`ExifTool`)**: Khi chọn ảnh (`.jpg`, `.jpeg`, `.tif`, `.nef`, `.arw`, `.dng`, `.xmp`), ứng dụng tự động trích xuất toàn bộ thẻ `crs:*` và phân loại theo 6 nhóm (`WB & Light`, `Tone Curve`, `HSL / Color Grade`, `Detail / NR`, `Look / Profile`, `Vignette / Grain`).
- **Xuất Preset & Profile chuẩn Adobe**:
  - **Lưu XMP**: Xuất file `.xmp` cạnh ảnh nguồn.
  - **Lưu XMP Đảo Ngược**: Đảo ngược các thanh kéo (`Exposure2012`, `Contrast2012`, `Highlights2012`, `Shadows2012`, `Tint`, `HSL`, `ToneCurvePV2012*`, ...) để đưa ảnh đã chỉnh tiệm cận về ảnh gốc, đồng thời tự động gửi thông số sang tab **Develop** của Lightroom Classic.
  - **Xuất Preset Lightroom**: Lưu Develop Preset `.xmp` vào `%APPDATA%\Adobe\CameraRaw\Settings\<Group>\`.
  - **Xuất Profile Lightroom**: Lưu Profile `.xmp` (`PresetType="Look"`, tự sinh `UUID`, hỗ trợ thanh `Amount`) vào thư mục CameraRaw Settings.
- **Đồng bộ trực tiếp với Lightroom Classic (`Open Lightroom`)**:
  - Đi kèm plugin `ExifXmpSync.lrplugin` (nút **⚙️ Setup Plugin** tự cài vào `%APPDATA%\Adobe\Lightroom\Modules\ExifXmpSync.lrplugin`).
  - Gửi thông số trực tiếp sang ảnh đang mở trên Lightroom Classic, hỗ trợ cập nhật thanh kéo trực tiếp khi đang ở tab **Develop** (`LrDevelopController`).

### Tab `LUT Studio`
- **Chuyển đổi 3D LUT hàng loạt**: Hỗ trợ qua lại giữa `.xmp` (Adobe Camera Raw Look/RGBTable), `.cube`, `.3dl` với các kích thước lưới `11³`, `17³`, `32³`, `33³`, `64³`.
- **Export LR profile**: Chuyển đổi trực tiếp các file LUT sang Profile `.xmp` (`PresetType="Look"`) và lưu vào thư mục Lightroom Profile (`%APPDATA%\Adobe\CameraRaw\Settings\<Cluster>\`).
- **Làm mượt LUT (Smooth)**: Làm mượt 3D LUT với thanh cường độ, bảo vệ biên, nội suy tricubic và xem trước **Trước / Sau**.

---

## Cấu trúc thư mục

```text
.
├── code2.py                  # Ứng dụng chính (PySide6 Dark UI + LUT Studio)
├── code.py                   # Phiên bản Tkinter
├── exiftool.exe              # ExifTool CLI trích xuất XMP/EXIF
├── exiftool_files/           # Thư viện đi kèm ExifTool
├── ExifXmpSync.lrplugin/     # Plugin Lua đồng bộ trực tiếp sang Lightroom Classic
│   ├── Info.lua
│   ├── ApplyCore.lua
│   ├── SyncInit.lua
│   └── ApplyNow.lua
└── docs/
    ├── exif-lightroom-preset.png
    └── lut-studio.png
```

---

## Yêu cầu & Chạy ứng dụng

- **Python 3.10+** (Windows)
- Thư viện Python:
  ```bash
  pip install PySide6 numpy Pillow
  ```
- Chạy giao diện chính (`code2.py`):
  ```bash
  python code2.py
  ```
- Hoặc chạy phiên bản Tkinter (`code.py`):
  ```bash
  python code.py
  ```
