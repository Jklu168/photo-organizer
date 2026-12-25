# 照片整理工具

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![Releases](https://img.shields.io/github/v/release/Jklu168/photo-organizer?label=Releases&color=brightgreen)](https://github.com/Jklu168/photo-organizer/releases)

一鍵把雜亂的照片依「年-月-地點」整理好資料夾，並找出重複照片移到「待刪」，Windows 與 macOS 都能用的免費小工具。

![照片整理工具介面](docs/screenshot.svg)

> ### 🛡️ 安心使用
>
> - **預設只預覽**：第一次產生的是「整理計畫」，**不會修改、重新命名或移動任何檔案**，你可以先慢慢看。
> - **絕不刪除照片**：程式**不會刪除任何原始照片**。
> - **重複照片只是搬走**：判定為重複的照片只會**移到**根目錄下的 `待刪/<年份>/`，由你自己檢查後再決定要不要刪除。
> - 真正執行前會再跳出確認視窗，按「是」才會開始整理。

## 快速下載（免裝 Python）

不想安裝 Python、也不想用終端機的話，直接下載打包好的執行檔，點兩下就能開啟彩色視窗：

👉 **下載頁：https://github.com/Jklu168/photo-organizer/releases**

### Windows

1. 在下載頁最新版本的 **Assets** 裡，下載 `PhotoOrganizer-Windows.exe`。
2. 點兩下 `PhotoOrganizer-Windows.exe` 即可開啟。
3. 如果出現藍色的「Windows 已保護您的電腦」（SmartScreen），因為程式沒有購買數位簽章，請按「**其他資訊**」→「**仍要執行**」。

### macOS

1. 在下載頁最新版本的 **Assets** 裡，下載 `PhotoOrganizer-macOS.zip`。
2. 點兩下 zip 解壓縮，得到 `PhotoOrganizer.app`，可以把它拖到「應用程式」資料夾。
3. **第一次開啟**：因為程式沒有經過 Apple 公證，直接點兩下可能會說「無法打開」。請對 `PhotoOrganizer.app` **按右鍵（或按住 Control 點一下）→ 選「打開」→ 再按「打開」**，之後就能直接點兩下開啟。
4. 如果仍被擋住，到「系統設定 → 隱私權與安全性」，往下找到提示後按「**強制打開**」。
5. 如果出現「已損毀，無法打開」，打開「終端機」執行下面這行（把路徑換成 app 實際位置）後再重新打開：
   ```bash
   xattr -dr com.apple.quarantine /Applications/PhotoOrganizer.app
   ```

> 目前最新版本是 [v1.0.0](https://github.com/Jklu168/photo-organizer/releases/tag/v1.0.0)。macOS 執行檔是在 Apple Silicon（arm64）上打包的，適用於 M1 及更新的 Mac；Intel Mac 請改用下面「安裝」的方式從原始碼執行。

依照片的 EXIF 拍攝日期與 GPS 地點，把照片資料夾重新命名為「年-月-地點」（例如 `2023-05-臺北市信義區`），並用 imagehash 感知雜湊找出重複或相似的照片，移到根目錄下的 `待刪/<年份>/`。也可以選擇把保留的照片重新命名為 `YYYYMMDD_HHMMSS.ext`。

**預設只會印出整理計畫，不會修改、重新命名或移動任何檔案。** 確認計畫後才需要執行。

## 安裝

需要 Python 3.9 以上（圖形介面需要 Tkinter；Windows 與 macOS 官方安裝程式已內含，Linux 若缺少請安裝 `python3-tk`）。

```bash
pip install -r requirements.txt
# 若要處理 HEIC 照片，再安裝：
pip install pillow-heif
```

## 圖形介面

不加參數直接執行即可開啟：

```bash
python photo_organizer.py
```

1. 按「瀏覽…」選擇照片根目錄，再按「掃描年份」。
2. 在「分年選擇」挑選要處理的年份（預設為最新的單一年份），或選「全部年份（依序分年）」。
3. 視需要調整相似門檻（phash 漢明距離，預設 5，越小越嚴格），以及是否勾選「線上查詢地點」。
   「同時重新命名照片（YYYYMMDD_HHMMSS）」預設為勾選；不想改照片檔名時取消勾選。
4. 按「產生整理計畫（預覽，不執行）」，下方會顯示完整計畫。此時不會變更任何檔案。
5. 可用「匯出計畫 (.txt)」先保存計畫。
6. 確認無誤後按「確認並執行計畫」，並在確認視窗按「是」才會真正執行。

掃描、計算雜湊、查詢地點與執行都在背景執行，介面不會卡住；進行中可按「取消」。變更根目錄、年份、門檻、地點查詢或照片重新命名選項後，先前的計畫會失效，需要重新產生。

## 命令列

```bash
# 列出可用年份
python photo_organizer.py --root "D:/照片" --scan-years

# 只產生 2023 年的計畫（預覽，不執行）
python photo_organizer.py --root "D:/照片" --year 2023

# 不連網查詢地點（只用快取，否則標為「未知地點」）
python photo_organizer.py --root "D:/照片" --year 2023 --no-geocode

# 調整相似門檻，並把計畫存成文字檔
python photo_organizer.py --root "D:/照片" --year 2023 --threshold 3 --save-plan 計畫.txt

# 全部年份，依序分年列出計畫
python photo_organizer.py --root "D:/照片" --year all

# 產生計畫後實際執行
python photo_organizer.py --root "D:/照片" --year 2023 --execute

# 同時規劃將照片重新命名為 YYYYMMDD_HHMMSS（預覽）
python photo_organizer.py --root "D:/照片" --year 2023 --rename-files

# 同時重新命名照片並實際執行
python photo_organizer.py --root "D:/照片" --year 2023 --rename-files --execute
```

未指定 `--year` 時只會列出可用年份，不會處理，也不會執行。

照片重新命名在命令列預設為**關閉**，需加上 `--rename-files` 才會規劃；`--no-rename-files` 可明確關閉。圖形介面的「同時重新命名照片（YYYYMMDD_HHMMSS）」則預設為**勾選**。

## 規則說明

- **支援格式**：`.jpg`、`.jpeg`、`.png`、`.webp`、`.tif`、`.tiff`、`.bmp`；安裝 pillow-heif 後另支援 `.heic`、`.heif`。
- **日期**：依下列優先順序決定照片日期：
  1. EXIF：依序採用 DateTimeOriginal、DateTimeDigitized、DateTime。
  2. 沒有 EXIF 日期時，使用原檔案修改時間（st_mtime，須可讀取且大於 0）。
  3. 修改時間無法讀取或無效時，從原始檔名擷取日期時間：支援 YYYYMMDD_HHMMSS（後面可接毫秒，例如 20260301_131216599_iOS.jpg、IMG_20230510_142030.jpg、PXL_20240102_093015123.jpg、Screenshot_20240102-093015.png）、YYYY-MM-DD HH.MM.SS（例如 2023-05-10 14.20.30.png、Screen Shot 2024-03-01 at 14.20.30.png），以及只有日期的 YYYYMMDD、YYYY-MM-DD（時間視為 00:00:00）。年份須在 1990–2099，且日期時間須合法，否則忽略。
  4. 以上都無法取得時，使用當下時間，確保不會中斷。
- **地點**：讀取 EXIF GPS，透過 OpenStreetMap Nominatim 反查繁體中文名稱（縣市＋鄉鎮市區）。座標四捨五入到小數第 3 位後快取在根目錄的 `.photo_organizer_geocache.json`，線上請求每秒最多 1 次。沒有 GPS、離線或查詢失敗時使用「未知地點」。快取檔只在實際執行計畫時寫入，預覽不會寫入任何檔案。使用線上查詢時請遵守 Nominatim 使用政策，大量照片第一次查詢會比較久。
- **資料夾重新命名**：只處理「直接含有照片」的資料夾；根目錄本身與 `待刪` 資料夾不會被重新命名。代表年-月與地點取資料夾內照片中出現次數最多者。資料夾歸屬的年份為代表年-月的年份。名稱衝突時加上 `-2`、`-3`；不合法的檔名字元會被移除。
- **重複照片**：以 phash 比較，漢明距離小於等於門檻即視為重複（相似關係會串連成同一群組）。每組保留最佳的一張：解析度最高 → 檔案最大 → 檔名最早，其餘移到 `待刪/<照片年份>/`。目的地已有同名檔案時改用 `名稱_1`、`名稱_2`。程式不會刪除任何照片，請自行檢查 `待刪` 後再決定是否刪除。
- **照片重新命名（可選）**：依每張照片的拍攝時間（與上面相同的日期來源順序）把保留的照片改名為 `YYYYMMDD_HHMMSS.ext`，副檔名轉為小寫，例如 `20230510_100005.jpg`。同一資料夾內同一秒有多張照片（例如連拍）時，依原檔名排序加上 `_01`、`_02`……，例如 `20230510_100000_01.jpg`。已經是目標名稱的照片不會變更。要移到 `待刪` 的重複照片不會改名，移過去時保留原檔名，方便追溯。目標名稱若被不會移動的其他檔案占用，會改用下一個可用的 `_NN`。改名採兩階段暫存方式，名稱互換也不會互相覆蓋。只處理本次選擇年份的照片。
- **分年處理**：重複照片只在同一年份的照片之間比對；處理某一年不會動到其他年份的資料夾與照片。
- **執行順序**：先移動重複照片，再於原資料夾內重新命名照片（若有啟用），最後由深到淺重新命名資料夾（透過暫存名稱避免名稱互換時互相覆蓋），不會覆蓋既有檔案。

## 常見問題

- **macOS 打開後是一片空白或白色視窗**：通常是用到 macOS 內建的舊版 Python（Tk 太舊）。請到 [Python 官方 macOS 下載頁](https://www.python.org/downloads/macos/) 安裝新版 Python，或改用上面「快速下載」的 `.app`。
- **出現 `ModuleNotFoundError: No module named 'PIL'`（或 `imagehash`、`geopy`）**：套件還沒裝好，請在專案資料夾執行 `pip install -r requirements.txt`（macOS 可用 `pip3`）。
- **出現 `Could not open requirements file ... requirements.txt`**：終端機目前不在專案資料夾。先輸入 `cd `（後面加一個空白），把專案資料夾拖進終端機，按 Enter，再重新執行。
- **iPhone 的 `.heic` 照片沒有被處理**：需要另外安裝 `pip install pillow-heif`。免裝 Python 的執行檔若未包含此套件，會略過 HEIC / HEIF。
- **地點都顯示「未知地點」**：照片可能沒有 GPS 資訊；或是沒有網路、線上查詢被關閉。第一次線上查詢需要網路，查過的地點會存進快取。
- **查地點時出現憑證錯誤（macOS）**：到安裝 Python 時出現的資料夾，點兩下 `Install Certificates.command`，再重新開啟程式。
- **想反悔**：執行前可以先備份照片資料夾。重複照片都還在 `待刪` 裡，沒有被刪除，可以自行搬回原處。

