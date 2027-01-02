# EntrepreneurAgenda

企業家國際演講會 Club Management 系統：帳號密碼或 Microsoft 帳號登入、議程產生、角色安排、會員與分會管理、Pathways 目錄、社群發文（AI 文案／生圖、發布到 FB／IG／Threads），以及讓 AI 助理透過 **MCP** 操作系統。

## 架構

| 層 | 技術 | 說明 |
|----|------|------|
| 前端 | **Next.js 15** + React 19（App Router，`app/`） | 每個頁面一個 `app/<route>/page.js`；`middleware.js` 在 edge 驗登入 cookie。`package.json` 的 `overrides` 把 Next 鎖死的 postcss／nanoid 拉到已修補的版本 |
| 前端 → 後端 | `/svc/*` 代理（`app/svc/**`） | 瀏覽器只拿得到 httpOnly 的 `auth_token` cookie，代理在伺服器端把它轉成 `Authorization: Bearer` 送到 FastAPI。前端一律用 `lib/api.js` 的 `apiJson()` |
| 後端 | **FastAPI**（`api/index.py`，單一檔案） | 所有 `/api/*`、OAuth 與 MCP 端點；Vercel 上是 Python serverless function |
| 資料庫 | Neon PostgreSQL，**Alembic** 管 schema | 見「Database Migration」 |
| 檔案 | Cloudflare R2（Vercel 與樹莓派各用自己的 bucket）；程式也支援 Azure Blob | 前端拿 presigned URL 直傳。設了 `AZURE_STORAGE_ACCOUNT`／`AZURE_STORAGE_CONTAINER` 就用 Blob，見「檔案儲存：R2 與 Azure Blob」 |

## 專案結構

```
EntrepreneurAgenda/
├── app/                      # Next.js 頁面（App Router）
│   ├── layout.js / globals.css
│   ├── login/                # 登入 / 自行註冊 / Microsoft 登入與申請（支援 ?next= 回跳）
│   ├── home/                 # 會務 Dashboard
│   ├── agenda/               # 議程表產生器（公開網址是 /index，見 next.config.mjs）
│   ├── roles/                # 角色安排（多場例會 × 角色矩陣，角色來自 lib/meetingRoles.json）
│   ├── social/               # 社群發文
│   ├── email/                # Email 行銷（編輯器、名單、寄送結果）
│   ├── member/               # 會員管理
│   ├── club/                 # 分會管理（品牌、版型設定、社群帳號、分會 AI 金鑰）
│   ├── machines/             # 機台管理（電子名牌配對、綁定會員）
│   ├── badge/                # 我的名牌（會員改自己名牌上的內容）
│   ├── activities/           # 活動抽人（分組、報到、抽一位讓名牌亮燈）
│   ├── pathways/             # Pathways 目錄管理（system_admin）
│   ├── change-password/      # 修改密碼 / 首次登入強制改密碼
│   ├── oauth/authorize/      # MCP 客戶端的 OAuth 同意畫面
│   ├── settings/             # 每位使用者的設定：個人資料、登入方式、已授權的應用程式
│   └── svc/                  # 同源代理：cookie → Bearer → FastAPI
│       ├── [...path]/route.js
│       └── auth/
│           ├── {login,logout,register}/route.js    # 登入時把 JWT 寫成 httpOnly cookie
│           └── microsoft/{start,callback}/route.js # Microsoft 登入：state / PKCE / nonce cookie、回呼後設 cookie
├── components/Sidebar.js     # 側邊選單
├── lib/
│   ├── api.js                # apiFetch / apiJson（打 /svc/*）
│   ├── auth.js               # 角色輔助函式、applyRoleUI()
│   ├── agendaTemplates.js    # 議程版型引擎（AGENDA_TEMPLATES + 每版型 manifest / 預設素材 / 語言能力）
│   ├── postTemplates.js      # 社群海報版型
│   ├── socialPlatforms.js    # 各平台字數、圖片規則（資料在 socialPlatforms.json，後端也讀）
│   ├── pathways.js           # Pathways 目錄載入與查詢
│   ├── rolesSheet.js         # 角色表 Google Sheet 匯入解析
│   └── memberAutocomplete.js # 會員自動完成（下拉建議 + 可自由輸入）
├── public/media/             # 靜態圖片（各版型預設 logo / QR）
│   ├── toastmasters_logo.png
│   ├── Entrepreneur/  ChillHiHigh/  China/
├── middleware.js             # 未登入導向 /login；/api、/svc、/.well-known 放行
├── next.config.mjs           # 舊 .html 網址轉址、/index → /agenda
├── api/index.py              # FastAPI（本地開發 & 正式環境共用）
├── api/_postgen/             # 受控貼文引擎（整併自 PostGenerator；底線開頭，Vercel 不會當成 function）
├── tests/                    # pytest：引擎單元測試 + 對測試資料庫的 API／MCP 測試
├── requirements.txt          # Python 套件
├── package.json              # Node 套件（next / react / jose）
├── vercel.json               # /api/* 與 /.well-known/* 交給 api/index.py
├── alembic.ini
├── .env                      # 本地環境變數（不進版控）
└── migrations/
    ├── env.py                # 讀取 DATABASE_URL
    └── versions/             # 0001 … 0017，見「Database Migration」
```

---

## 重大架構變更（v2）

> **members 資料表已廢棄。** 每位 `user` 就是一位 club member，`level` 直接存在 `users` 資料表。

| 舊版 | 新版 |
|------|------|
| `members` 獨立資料表 | 改為 `users.level` 欄位 |
| 自行註冊即可登入 | 自行註冊 → `pending`，需管理員審核 |
| 無首次改密機制 | admin 建立帳號後 `must_change_pw=true`，首次登入強制改密碼 |
| `/api/members` | 由 `/api/users` 取代 |

---

## 議程版型引擎（分會專屬版型）

企業家版的演講單元可選「工作坊」，並填寫引言、講師介紹。這些內容儲存在該篇演講的
`sessionType`、`introduction`、`speakerBio`，網頁及 Word 都從同一份資料讀取；不必將介紹塞進公告。
`speakerBold`（預設 false）決定企業家版型的網頁、PDF、JPG 是否把工作坊講師／主持人姓名加粗；Word 的字重由範本決定。
`upcomingDates`（議程編輯頁「之後例會日期」，每場各自填）印在企業家版型的會議日期行下方，空白則不印；Word 用 `{{之後例會日期}}`。
工作坊仍計入「演講整段」時長，網頁的備稿段落會扣掉工作坊分鐘。請將工作坊排在一般演講之後。
「贈感謝狀」可指定分鐘，包含在結尾時長內；剩下的時間分配給總主持人。
企業家 Word 範本可使用 `備稿演講`、`工作坊` 迴圈，以及 `備稿分鐘`、`主持結尾分鐘`、`頒獎分鐘`、`頒獎時間` 標記。
工作坊迴圈內有 `講題`、`講者`、`引言`、`講師介紹`、`時間`、`分鐘`。
舊範本的 `演講` 迴圈仍保留全部演講，更新範本才會改為獨立的工作坊區塊。

每個分會可擁有**自己的品牌**與**獨立的議程版型**。版型與其所有相關設定（欄位、預設素材、語言能力）**集中定義於 `lib/agendaTemplates.js`，是單一事實來源**——新增/調整版型基本上只動這個檔案（＋樣式）。

### 版型物件（`AGENDA_TEMPLATES[key]`）

| 屬性 | 說明 |
|------|------|
| `key` / `label` | 版型代號（對應 `clubs.template_key`）與下拉顯示名稱 |
| `render(data, club, ctx)` | 產出 HTML（回傳字串＝單頁；字串陣列＝多頁） |
| `langToggle` | `false` → 隱藏語言切換並固定 `fixedLang`（見「語言能力」） |
| `fixedLang` / `bilingualNames` | 固定渲染語言；`bilingualNames` 讓成員姓名顯示「English 中文」 |
| `assetDefaults` | 分會未上傳時的預設圖（key 用 `logo_url` / `fb_qr_url`…） |
| `fieldDefaults` | 預設值（如 `timeRange` / `venue`） |
| `settings` | **版型專屬欄位 manifest**（見下） |

輔助函式：`templateAssetDefaults(key)`、`templateFieldDefaults(key)`、`applyTmplVisibility(root, key)`。

### 運作方式

- `app/agenda/page.js` 渲染時 `getActiveClub()` 解析目前分會 → 依 `template_key` 取版型 → `render()` 產出 HTML，外層套 `.tmpl-<key>` class。
  - `system_admin`：版型 / 品牌取自議程上方「所屬分會」下拉（從 `/home` 點「新建議程」會以 `?club_id=` 自動帶入所選分會）。
  - `club_admin` / `club_member`：自動取自己所屬分會。
- 品牌與版型為**即時解析**（不快照進 `agendas.data`）。
  - ✅ 編輯分會品牌後，該分會所有議程自動套用新資料。
  - ⚠️ 變更某分會的 `template_key` 會讓其**既有議程**也改用新版型呈現。
- 未設定欄位的 fallback 鏈：分會設定 → 該版型 `fieldDefaults` / `assetDefaults` → 標準版預設。預設圖集中於 `media/Entrepreneur/`（企業家）與 `media/ChillHiHigh/`（Chill Hi High）。

### 語言能力（依版型）

- `standard` / `entrepreneur`：提供中/英切換（設定選單的「語言」）。
- `chillhihigh`：中英混用，**隱藏「語言」切換**、固定渲染語言，且成員姓名顯示「English 中文」。
- `app/agenda/page.js` 於 `updatePreview()` 依版型旗標顯示/隱藏「語言」選單並 pin 語言。

### 版型專屬欄位 manifest（`template.settings`）

每個版型專屬欄位**只在 manifest 宣告一次**，`/club`（`app/club/page.js`）的「版型設定」modal 會據此**動態產生**欄位（含填值與存檔）：

```js
{ key, label, type:'text|textarea|image', store:'column|setting',
  group:'basic|template', section, row, placeholder }
```

- `store`：`column` = 存 `clubs` 頂層欄位（如 `charter_no`）；`setting` = 存 `clubs.settings` JSONB。
- `group`：`basic`（分會管理頁「編輯」視窗）/ `template`（「版型」視窗）。分會列表每列有「編輯」「版型」兩顆按鈕，開啟同一 modal 的兩種檢視。
- 圖片欄位透過既有 `/api/upload/presign` **延後上傳**；未上傳時預覽顯示 `assetDefaults`。
- 存檔採 **merge-based**：以現有分會記錄為基底，只覆寫當前版型 manifest 管的欄位（後端 PUT 為 full-replace，避免洗掉他版型欄位）。

目前 `clubs.settings` 內的鍵：
- 表頭/結尾：`slogan`（標語）、`transit`（交通）、`closingLine`（結尾句）
- 議程資訊：`timeRange`（預設時間；日期仍動態帶入當日）、`venue`（預設地點）、`scheduleZh` / `scheduleEn`（會議日期行，隨語言顯示；標準版 fallback 到 `t('meetingSchedule')`）
- 第二頁宣傳後頁：`upcomingMeetings`、`specialEvent`、`membershipFee`、`ig_qr_url`、`page2_hero_url`、`page2_img2_url`

> `venue` / `timeRange` 為**每場可覆寫的預設值**：`applyDefaultState()` 依「分會設定 → 版型 `fieldDefaults` → 標準版」帶入議程表單，仍可逐場修改。

### 每場欄位（存 `agendas.data`，跨版型相容、optional）

- `boardWriter`、`photographer`、`tableTopicsQuestion`
- `signals`：時間管理綠/黃/紅牌（每類別可手動編輯，預設帶入標準計時規則）
- `speeches[].speechLang`：每篇演講語言（`en` / `zh`）。**Chill Hi High** 依此把對應（同索引）的個別講評員標示為「英語講評員 / 國語講評員」。
- `evalEvaluators[]`：**講評員講評**（Evaluator's Evaluator）——負責講評個別講評員的人。排在**總講評之後**、仍在講評環節內，**可以沒有，最多 3 位**（`MAX_EVAL_EVALUATORS`）。舊議程沒有這個鍵＝沒有這個角色，5 個版型都支援；`evalMins` 的自動值也會把它算進去。
- `timeOverrides`／`durationOverrides`／`durationLabels`：議程表上的時刻與時長覆寫（見下）

---

## 時間與時長：全部可手動覆寫（`/index` ⏱ 時間設定）

議程表上**每一個**時刻與時長都保留自動計算，同時都能逐場手動指定。**空白 = 自動**。

### 各段開始時刻（`timeOverrides`，議程表「時間」欄）

`receptionStart`、`openingStart`、`speechStart`（多元單元）、`preparedSpeechStart`、`photoStart`、`topicsStart`、`evalStart`、`closingStart`、`sharingStart`，另有 `endTime`（推算休息／即席問答彈性時間的目標結束時刻）。

> **釘住某一段後，後面各段會從該時刻往下推算**——所以指定一個時刻是「整場往後挪」，不會出現與後續各列互相矛盾的時間。上游的釘選仍然有效。
> 格式須為 `H:MM` / `HH:MM`，不合格式即忽略並回到自動值。

### 各段時長（`durationOverrides`，議程表「時長」欄）

`receptionMins`、`openingMins`、`speechMins`、`photoMins`、`intermissionMins`、`topicsMins`、`evalMins`、`closingMins`、`sharingMins`。

自動值的算法：

| 欄位 | 自動計算 |
|------|----------|
| `speechMins` | Σ 各篇演講時長上限 + 4′ 換場 + 總主持人串場（`durationSettings.tmeMins`） |
| `evalMins` | （個別講評 + 講評員講評）每位 3′ + 固定報告 12′ + 總講評串場（`durationSettings.geMins`） |
| `topicsMins`／`intermissionMins` | 吸收距離 `endTime` 的剩餘時間（各上限 +10′）；任一邊被手動指定時，另一邊才吸收剩餘 |
| 其他 | 固定預設值（報到 20′、開幕 10′、拍照 5′、結尾 6′、分享 5′） |

### 分會預設時長（`clubs.settings.default*Mins`）

報到、中場休息、即席問答三段可以在「分會管理 › 版型設定 › 預設時長」設定分會的預設分鐘數（`defaultReceptionMins`、`defaultIntermissionMins`、`defaultTopicsMins`；standard、entrepreneur、chillhihigh 版型）。優先順序：**這一場的 `durationOverrides` → 分會預設 → 上表的自動值**。

- 中場休息／即席問答一旦有分會預設，就和逐場手動指定一樣**固定**，不再吸收距離 `endTime` 的剩餘時間；沒設的那一邊照舊吸收。
- MCP：`update_club` 的 `settings` 可寫這三個鍵（0–240 的整數，空字串或 `null` 刪除）；`update_agenda` 的 `fields.durationOverrides` 可逐場改各段時長，只改有給的，空字串或 `null` 還原自動。

### 講評區固定列時長（`durationLabels`）

`個別講評 2'~3'`、`計時員報告 1'`、`贅語報告 1'`、`語言講評 3'~5'`、`總講評 3'~5'`、`講評員講評 2'~3'` 原本寫死在版型裡，現在改為每場可編輯的**顯示字串**（可填區間，不參與加總運算），與 `signals` 同一套模式：載入時 merge 到預設值上，舊議程自動沿用原本字樣。

> 版型端從 `ctx.durationLabels` 取用，並以 `lib/agendaTemplates.js` 的 `DEFAULT_DURATION_LABELS` 作最後防線。`standard` 與 `entrepreneur` 已改為資料驅動；`chillhihigh` 的講評列本來就用 `signals` 的綠/黃/紅欄，不受影響。

### 每個欄位旁的「自動: X」與 ⟳

提示顯示的是**該欄自己解除釘選後會變成的值**（上游釘選仍計入），也就是 ⟳ 按下去會還原成的那個值——由 `autoValueFor(key)` 針對單一欄位重算得出，因此提示不會和實際結果矛盾。

> **相容性**：舊版曾把「報到開始」存成 `timeOverrides.openingStart`，而 `openingStart` 現在是「開幕」那一段的獨立釘選。載入時以「有沒有 `receptionStart` 這個鍵」判斷新舊格式，舊資料會遷移到 `receptionStart`，不會被誤讀成新的開幕釘選。

### 多頁版型

版型 `render()` 可回傳 **字串（單頁）或字串陣列（多頁）**。`#agendaPages` 把第 1 頁放進 `#agendaPreview`、其餘頁以 `.extra-page` 兄弟節點呈現；PDF 匯出用 html2pdf 的 `pagebreak: { before: '.extra-page' }` 自動分頁。`chillhihigh` 即回傳 `[議程頁, 宣傳後頁]` 兩頁。

### 依版型顯示表單區塊（統一 `data-tmpl`）

議程表單中版型專屬區塊以 `data-tmpl="<key>"` 標記；`app/agenda/page.js` 的 `applyTemplateFields()` 呼叫共用的 `applyTmplVisibility()` 依目前版型顯示 / 隱藏。（「版型設定」modal 則直接依 manifest 產生欄位，不需此屬性。）

### 新增一個版型

1. 在 `lib/agendaTemplates.js` 的 `AGENDA_TEMPLATES` 新增 entry：`key` / `label` / `render`，視需要加 `langToggle` 等語言旗標、`assetDefaults` / `fieldDefaults`、`settings` manifest。
2. 在 `app/agenda/agenda.css` 以 `.tmpl-<key>` 命名空間撰寫樣式（勿污染其他版型）。

> 「版型設定」modal 欄位、預設值/預設圖、分會版型下拉（`TEMPLATE_OPTIONS`）皆會**自動跟上**——欄位只需在 manifest 宣告一次。

> 內建版型：
> - `standard`（標準版：仿 TI 官方酒紅色議程，新分會預設；幹部名單在「版型」設定填，每年 7/1 交接後更新）
> - `entrepreneur`（企業家）
> - `chillhihigh`（雙語幽默版／Chill Hi High：中英混用、內嵌綠/黃/紅時間牌欄、個別講評員依演講語言標示、底部 Meeting Roles 說明；**兩頁**：議程頁 + 宣傳後頁）
> - `china`（CHINA Toastmasters／CHANGE IN ACTION：固定流程表 `CHINA_SCHEDULE`、全英文、附「下一場」角色欄；**兩頁**）

#### 版型命名

- `standard`（標準版）仿國際演講會官方酒紅色 A4 議程範本：上方酒紅橫幅（Logo、分會名稱與編號、主題），左欄列日期、幹部名單、例會資訊與分會使命，右欄是議程。它是新分會的預設值；未設定或不認得的 `template_key` 一律退回它，所以不會帶到任何分會的真實資訊。它原本叫 `compact`，migration `0022` 改名。
- 原本另有一個凍結的舊 `standard`（企業家版的副本），最後一個使用它的分會（Entrepreneur Toastmasters）改用 `entrepreneur` 後，連同它的 CSS 一起移除。
- `entrepreneur` 是企業家分會自己的版型，版面要改就改這裡，樣式在 `.tmpl-entrepreneur`。

每個版型的樣式都收在 `agenda.css` 的 `.tmpl-<key>` 命名空間裡。

仍然保持全域的只有兩樣，都是刻意的：

| 選擇器 | 為什麼不收進命名空間 |
|--------|------------------|
| `.agenda-page` | 所有版型共用的 A4 紙張外框（尺寸、邊距、字型、陰影），`page.js` 對每個版型都掛這個 class |
| `.tc-g` / `.tc-y` / `.tc-r` | 時間規則的紅黃綠色塊，企業家版的右側面板與 **CHINA 第二頁**的 Time Control 表格共用 |

---

## 一個分會多個議程版型

「議程管理」（`/home`）右上角的「**議程版型**」按鈕（`club_admin` 以上；系統管理員要先選分會）集中管理分會的所有版型，例如一般例會、特別活動、演講比賽。每個版型有名稱、網頁版型（`standard`…，也決定編輯頁有哪些欄位）和 Word 範本。編輯議程時用表單最上面的「議程版型」下拉選單切換。

- **資料**：預設版型就是原本的 `clubs.template_key` + `settings.word_template_url`／`word_template_url_en`（名稱在 `settings.agenda_template_name`）；其他版型在 `settings.agenda_templates`：`[{ id, name, template_key, word_template_url }]`。不需要 migration。其他版型只有一份 Word，中英文場都用它。
- **議程用哪一個**：`agendas.data.templateId`；沒有這個鍵（舊議程）、空字串、或該版型已被刪除，都用預設版型。
- **套用方式**：`lib/clubTemplates.js` 的 `clubForTemplate()` 把版型的設定疊到分會資料上，渲染、預覽、匯出都不必知道有多個版型。
- **寫入**：只透過 `PUT /api/clubs/{id}/agenda-templates`；`PUT /api/clubs/{id}` 會保留資料庫裡的版型設定，不會被舊頁面蓋掉。不再使用的 Word 檔會一併刪除。
- 角色安排頁顯示「畫面上這些例會的版型」會印出的角色（聯集）。
- MCP：`list_agenda_templates`／`save_agenda_template`／`delete_agenda_template` 管理版型，`create_agenda`／`update_agenda` 用 `template`（名稱或 id）選版型；預設版型的 Word 範本用 `set_word_template`；`export_agenda` 會照該場議程選的版型輸出。

### 線上編輯範本

「議程版型」視窗裡，上傳 Word 後按「**線上編輯**」：左邊是文件預覽，點一段文字，在右邊把全部或反白的部分換成欄位（`{{標記}}`）；沒換的文字每場都一樣。表格列可以設成「依人數重複」（`{{#演講}}`…），也可以刪除列或段落、復原。

- 只改 `word/document.xml`，而且只換有變動的文字，字型、底色、圖片都保留。編輯邏輯在 `lib/wordTemplateEdit.js`（有單元測試），畫面在 `components/WordTemplateEditor.js`。
- 點擊對應段落的方法：預覽用的副本在每段開頭放一個書籤，docx-preview 會畫成帶 id 的元素；存出去的檔案沒有這些書籤。
- 按「完成編輯」時跑和上傳一樣的檢查，標記寫壞會擋下來；要再按「議程版型」視窗的「儲存」才會上傳。
- 圖片、文字方塊、頁首頁尾不能在這裡改，要回 Word 修改。

## Word 匯出與自訂 Word 範本

議程頁「設定」選單的「下載 Word」會產生一份可在 Word 裡修改的議程，給版面與分會習慣不完全相符、需要下載後自行調整的情況。

- **範本來源**：分會在「議程管理 › 議程版型」上傳的 .docx。預設版型**中文場、英文場各一份**（`clubs.settings.word_template_url`／`word_template_url_en`，檔案放 R2，透過 `/api/image-proxy` 讀取）。下載 Word 依序用：該場語言的範本 → 中文場範本 → 內建的 `public/templates/agenda-default.docx`（仿標準版）。**沒有中英切換的網頁版型**（`langToggle: false`：Chill Hi High、CHINA）語言是固定的，只上傳其中一格也會套用。
- **移除範本**：「移除範本」按下並儲存後，設定清掉、R2 上的檔案也一併刪除（替換新範本時舊檔同樣刪除；只刪本分會目錄下的檔案）。MCP 用 `set_word_template` 的 `clear: true`。
- **PDF／JPG 也跟著 Word 版型**：分會**有上傳該場語言的範本**時，議程頁的「下載 PDF／JPG」與 MCP 的 `export_agenda` 都改用 Word 版型——瀏覽器照「下載 Word」同一套程式填好 .docx，送到 `/api/word-render`，伺服器用 LibreOffice 排版成 PDF、poppler 切成每頁一張 JPG。沒有該語言的範本（例如只上傳中文場、這場是英文場）就照舊截網頁議程。設定選單的下載按鈕下方會寫出這次用的是哪一種。
- **即時預覽也跟著 Word 版型**：同樣的條件（該場語言有上傳範本）下，議程頁右邊的預覽改成 Word 版型——每次改欄位（停 0.3 秒後）就用「下載 Word」同一套程式填好 .docx，交給 [`docx-preview`](https://www.npmjs.com/package/docx-preview) 在瀏覽器裡畫出來，不經過伺服器，所以每個網址都能用。它和 Word 很接近但不是 100% 一樣（分頁位置、字型、填滿頁面的高度可能有差），所以設定選單另有「精確預覽（與輸出相同）」：用 LibreOffice 排一次，就是「下載 Word」的預覽視窗（只有主機有轉檔程式時才出現）。設定選單的「預覽版型」可以切回網頁版型，選擇記在這台瀏覽器。網頁版型在 Word 模式下仍在畫面外照常排版，因為 Word 轉檔失敗時 PDF／JPG 會退回截它。
  - **只在 Docker 部署（樹莓派）**：`Dockerfile.api` 裝了 LibreOffice、思源黑體（Noto CJK）、Noto Color Emoji、Liberation（代替 Arial）、Carlito（代替 Calibri），映像約 740 MB。Vercel 沒有這些，`GET /api/word-render` 回 `available: false`，PDF／JPG 一律用網頁版型。
  - **字型**：Windows 的微軟正黑體、新細明體、標楷體不能放進伺服器（授權），`deploy/fonts/99-agenda-fonts.conf` 把它們對應到思源黑體／思源宋體。企業家與 Chill Hi High 的範本直接用 `Noto Sans CJK TC`，PDF 才會與 Word 一致；分會自己做的範本建議也用它。
  - **轉檔失敗**時退回網頁版型並告知原因，不讓下載整個失敗；同一時間只跑一個 LibreOffice（1 vCPU 的 VM），一份約 1 秒。
- **標記**：範本裡寫 `{{例會主題}}`、`{{總主持人}}` 這類中文標記，下載時換成當次例會資料。完整清單在 `lib/wordExport.js` 的 `WORD_FIELDS` / `WORD_LOOPS`，「議程版型」視窗的「可用的標記」也是從這份清單產生。
- **重複的列**：`{{#演講}}`…`{{/演講}}`（還有 `講評員`、`講評員講評`、`多元單元`）的開頭與結尾放在表格同一列，該列依人數重複；清單是空的時整列消失。
- **上傳檢查**：選檔當下在瀏覽器檢查。標記寫壞（例如迴圈沒關）會拒收並列出原因；系統不認得的標記只警告（下載時會是空白）；整份沒有任何標記也會警告（每場都會印出一樣的內容）。
- **填入引擎**：[docxtemplater](https://docxtemplater.com/)（`docxtemplater` + `pizzip`），全在瀏覽器執行，後端不經手 Word 檔內容。
- **改預設範本**：改 `scripts/build-word-template.mjs` 後執行 `node scripts/build-word-template.mjs`，重新產生 `public/templates/agenda-default.docx` 並一起 commit。
- **企業家、Chill Hi High 分會的範本**：`scripts/build-word-template-entrepreneur.mjs`、`scripts/build-word-template-chillhihigh.mjs` 依各自版型產生 `scripts/word-templates/` 下的 .docx；企業家另有英文場版本（加參數 `en` → `entrepreneur-en.docx`，文字同網頁英文議程，用 `{{例會時間說明英文}}` 與學習路徑的 `{{英文名稱}}`，填滿高度 160 mm）。這些不由系統內建，是以分會自訂範本的方式上傳（議程管理 → 議程版型）；改版後重新產生再上傳即可。範本裡的 Logo、QR、圖片是內建素材，分會換圖時也要重新產生。
- **Prestige（名仕）的範本**：`scripts/word-templates/prestige.docx`，由該分會自己的 Word 議程改成標記而來，沒有產生器，要改直接用 Word 編輯。網頁版型請選「標準版」，編輯頁才有它用到的欄位。頁尾印每場的「公告」「上一場最佳」，沒填就不印。
- **填滿頁面**：網頁議程會把表格拉到 A4 底部，Word 沒有這種功能。範本把議程表格的替代文字標題設為 `{{填滿:mm}}`，下載時（`lib/wordFit.js`）先依每列的字數、字級與欄寬估出它本來的高度，再把剩下的空間分給其他列（設為最小列高，文字多的列照樣長高），讓表格總高剛好是這個值；本來就超過的場次不動。估算的行高係數對 Word 校正過（Noto Sans CJK TC + Arial）。三個內建範本都有標：標準版 210 mm、企業家 148 mm、Chill Hi High 165 mm（第一頁；第二頁是主視覺與角色說明），由產生器呼叫共用的 `scripts/mark-fill-table.mjs` 寫進去，實測一般場次與滿場在 Word 裡都填到頁尾且不換頁。LibreOffice（VM 上的 PDF／JPG）每列本來就比 Word 高，所以留白會比 Word 多一些；4 篇演講、4 位講評員加長講題的極端場次，LibreOffice 會排到第二頁（這一場本來就沒有被拉高）。
- **圖片標記**：在 Word 放一張佔位圖片，替代文字設為 `{{主題圖片}}`，下載時換成該次例會上傳的主題圖片（裁成佔位圖的比例）；沒有上傳就保留佔位圖。清單在 `lib/wordExport.js` 的 `WORD_PICTURES`。

## 角色安排（`/roles`）

一頁規劃**多場例會**的角色：**每列一個角色、每欄一場例會**，直接在格子裡填人。

### 直接在矩陣裡新增例會

矩陣最右邊有一欄「＋」（沒有寫入權限的人看不到；完全沒有例會時空狀態畫面也有一顆等效的按鈕）：點下去彈出「新增例會」modal（`#addMeetingModal`，樣式比照 `/agenda` 既有的 modal 語彙），只要選日期、按「新增」就會呼叫跟「新建議程」頁一樣的 `POST /api/agendas`（只帶 `meetingDate`，其他欄位留給版型的 fallback 鏈補）。成功後直接把新例會插進目前的 `meetings` 陣列（依日期排序）並關閉 modal，不用整頁重新載入，馬上就能在新的那一欄填角色。新例會即使日期落在目前的日期篩選範圍之外也會顯示——避免建立後「消失」的錯覺；篩選範圍要到下次變更日期或重新整理才會重新套用。

每欄標題右上角也有一個「✕」可以刪除該場例會（同樣需要寫入權限），會先 `confirm()` 一次（若該場有未儲存的變更，訊息裡會多提醒一句），確認後呼叫 `DELETE /api/agendas/{id}`，成功就從 `meetings` 移除、矩陣就地重繪——議程本體跟角色安排是同一筆記錄，這裡刪掉之後 `/agenda` 那邊自然也不存在了，無法復原。

### 沒有另一套資料表

角色安排**不另存**——每一格讀寫的就是該場議程 `agendas.data` 裡**同一個欄位**（`app/agenda/page.js` 的 `collectData()` 那些）。因此：

- ✅ 在此頁排定角色 → 該場議程表**立即**顯示同一個人。
- ✅ 在議程產生器改角色 → 回到此頁重新載入即同步。
- ✅ 議程產生器只編輯它的版型用得到的欄位，但存檔時會**保留它沒顯示的欄位**（`app/agenda/page.js` 的 `savedData`）——在此頁排了、版型卻不印的角色，或分會自訂角色，不會被議程產生器的存檔洗掉。

### 角色目錄（`lib/meetingRoles.json`）——所有輸出共用的一份角色清單

所有可能出現的角色（各版型角色的聯集）只定義在 `lib/meetingRoles.json` 一處，所有地方都從這裡讀：

| 用到的地方 | 用來做什麼 |
|------|------|
| `/roles` 角色安排（`roleGroups()`） | 矩陣的分組與角色列、欄標題欄位（`meta` 裡 `header: true` 的） |
| Word 匯出（`lib/wordExport.js`） | 每個角色的 `{{標記}}`（`word` 欄位）、「可用的標記」說明、上傳檢查、`{{#所有角色}}` 迴圈 |
| 後端（`api/index.py` 啟動時讀同一份 JSON；`vercel.json` 以 `includeFiles` 一起打包） | MCP 的 `update_agenda` 欄位、`assign_roles` / `get_roles` / Google Sheet 匯入的角色 id 與「哪些版型會印出」 |

每個角色：`key`（`agendas.data` 欄位名）、`zh`／`en`、`group`（分組）、`templates`（**哪些內建議程版型會印出**，`null`＝全部）、`word`（Word 標記）。**新增角色只要在這裡加一筆**；若要某個網頁版型印出它，再到該版型的 `render()` 讀 `data[key]`。

角色的值不分版型，一律存在 `agendas.data[key]`——分會換版型、或 Word 範本用到網頁版型不印的角色，資料都在。

### 角色安排頁：版型不印的角色預設收起

矩陣預設只顯示**目前分會議程版型會印出**的角色；其餘角色收起，工具列的「顯示其他角色（N）」打開即可編輯（不是鎖住——排了人一樣會存，Word 範本等其他輸出可以使用，列名以斜體灰字標示）。某個收起的角色只要在載入的場次裡**已經排了人**，就會自動顯示，避免資料藏在看不到的地方。這和「這場例會剛好沒有這個名額」（`slotNote`，可直接輸入把名額補上）是兩件不同的事。

目前有 `templates` 限制的角色：

| 角色 | 會印出的版型 | 為什麼 |
|------|------|------|
| `callingToOrder` | standard／entrepreneur／china | Chill Hi High 的「致歡迎詞 Opening Remarks」那列讀的是 `welcomeTME` |
| `boardWriter`／`photographer` | chillhihigh | 只有 Chill Hi High 議程把板書、攝影列成獨立角色 |
| `timerAssistant` | chillhihigh | Chill Hi High 的例會角色表另外排一位計時員幫手 |
| `voteCounter` | china | CHINA 專屬的計票員 |
| `varietyHost` | standard／entrepreneur／chillhihigh | CHINA 沒有多元單元 |
| `wordOfTheDay`／`quizHost` | china | CHINA 專屬的每日一字、問答遊戲主持 |

### 分會自訂角色（`clubs.settings.custom_roles`）

分會可以在「版型」設定的「分會自訂角色」區自己新增角色（例如笑話大師、祈禱），**不用改程式**：

- 存成 `clubs.settings.custom_roles = [{ id, zh, en }]`；`id` 新增時產生、之後不變，所以改名不會遺失已排的人。
- 每場的值存在 `agendas.data.customRoles[id]`。
- 角色安排頁多出「分會自訂角色」分組；Word 範本用 `{{角色中文名}}` 帶入，也會出現在 `{{#所有角色}}`。
- 名稱不能和內建角色或 Word 標記同名（因為名稱就是 Word 標記），存檔時檢查。
- MCP 的角色 id 是 `custom_<id>`（`get_roles` 會列出該分會有哪些）。
- 角色表匯入時，列名跟自訂角色的中文名或英文名相同（不分大小寫、`-` 視同空白）就匯入該角色；內建角色優先，自訂角色不會搶走內建角色的列。
- 網頁議程版型目前**不會**印出自訂角色；要印的話是之後「版型可設定流程順序」的工作。

### 角色清單

| 分組 | 角色（`agendas.data` 欄位） |
|------|------|
| 會議主持 | `receptionHost`、`callingToOrder`、`welcomeTME`、`tme` |
| 計時 / 記錄 | `timer`、`timerAssistant`、`ahCounter`、`boardWriter`、`photographer`、`voteCounter` |
| 單元主持 | `varietyHost`（＝`varietySession.host`）、`tableTopicsMaster`、`wordOfTheDay`、`quizHost` |
| 指定演講 | `speeches[i].speaker`（動態，至少 3 列） |
| 講評 | `evaluators[i]`（動態，至少 3 列）、`langEvaluator`、`generalEvaluator`、`evalEvaluators[i]`（動態，0～3 列） |
| 結尾 | `awardsPresenter`、`sharingFeedback` |
| 分會自訂角色 | `customRoles[id]`（依分會設定） |

演講 / 講評的列數取**目前載入場次中的最大值**（最少 3 列）——CHINA 的 3 篇指定演講／3 位個別講評也是走這同一套 `speeches`/`evaluators` 陣列，沒有另外的資料結構。

`evalEvaluators[i]`（講評員講評）排在 `generalEvaluator` **之後**，跟議程表上的順序一致。它是選配角色，所以不設「最少 3 列」的底線，而是顯示「載入場次中的最大值 + 1」列（上限 3）——永遠留一格空的可以往下加，也不會在多數用不到的場次留下 3 排空格。

### CHINA 版型：跟其他版型一樣的固定欄位

CHINA 議程曾經是一份自由格式的逐列清單（`agendaRows`），已經改成跟其他版型相同的固定角色欄位——`lib/agendaTemplates.js` 的 `china` 版型內部有一張不對外匯出的 `CHINA_SCHEDULE`（該分會目前的週會流程表），每一列綁定要讀的欄位（例如 `Timer` 這一列讀 `data.timer`），純粹是 render() 排版用，角色安排矩陣完全不需要知道它的存在，就跟 standard/entrepreneur 一樣。

CHINA 議程表右側原本每列都有一欄「下一場負責人」（`assigneeNext`），現在**不再存進資料庫**，改成**列印/預覽議程時即時查詢**：`app/agenda/page.js` 的 `ensureNextMeetingRoles()` 依「分會 + 這場日期」查詢同分會日期最近的下一場例會（`GET /api/agendas?order=date_asc&date_from=<+1天>&limit=1`），把該場的角色欄位整包當作 `ctx.nextMeetingRoles` 傳給 `render()`；查不到（還沒建立下一場）就顯示空白。查詢結果有 cache（只在分會/日期真的改變時才重查），不會每次打字都打 API。議程編輯頁因此不再有「下次 Next Meeting Assignee」的手動輸入欄。

### 欄標題可編輯的每場欄位（`META_FIELDS`）

欄標題的**場次編號**（`meetingNo`）、**例會主題**（`meetingTheme`）、**主題題目**（`themeQuestion`）都可直接編輯，走與角色**完全相同**的 draft / dirty / merge 流程，但刻意**不列入角色列**——因此不算進「已指派」計數（主題不是人），且不套用會員自動完成。

它們是角色目錄 `meta` 裡標了 `header: true` 的欄位，同樣吃 `templates`，但與角色列相反：**不適用的欄位直接不顯示**（欄標題塞不下一排灰掉的空欄位），由 `activeMetaFields()` 過濾。要再開放其他每場欄位，在 `lib/meetingRoles.json` 的 `meta` 加一筆並標 `header: true`。

### 從 Google Sheet 匯入（`roles_sheet_url`）

不少分會的年度角色是先在 Google Sheet 上排的。那張表其實是角色矩陣的**轉置**——第一欄是角色名稱、每一欄是一場例會——所以可以整張對進來。

**綁定網址**：分會列表 →「版型」按鈕 → `例會角色匯入（Google Sheet）` 區塊的「角色表網址」。這是版型 manifest（`lib/agendaTemplates.js` 的 `chillhihigh.settings`）裡的一筆 `store: 'setting'` 欄位，因此存進 `clubs.settings.roles_sheet_url`，**不需要 migration**，也自動生出輸入框（同一套 manifest 驅動的 modal）。網址必須帶分頁編號（`#gid=…`）——請在該分頁上直接複製網址列的完整連結，否則抓到的會是第一個分頁。試算表的共用權限要設成「知道連結的任何人可檢視」。

**讀取**：`GET /api/clubs/{id}/roles-sheet`（`club_admin` 以上，且只能讀自己分會）。網址**不從 request 帶**，而是後端自己去 `clubs.settings` 讀出來再轉成 CSV export URL——因此這個端點無法被指向任意主機，瀏覽器也不必處理 Google 的 CORS。私有試算表 Google 會回 302 到登入頁而不是 4xx，所以後端額外檢查回應的 `Content-Type` 是不是 `text/csv`。

**對照**：`lib/rolesSheet.js` 是一支純函式模組（不碰 DOM、不發網路請求），把 CSV 轉成「每場例會一包 `{ 角色 id: 值 }`」，用的就是 `/roles` 既有的角色 id。幾個判斷：

| 試算表 | 對到 | 備註 |
|------|------|------|
| `會議時間` | 欄（`meetingDate`） | 認得 `2026/07/03`、`2026-7-3`、`2026.07.03`，也認得沒有年份的 `07/03`、`7/3`；認不出來的整欄略過。第一欄也可以寫 `Date`／`日期` 或留白——留白時取第一列「大半格子都是日期」的列 |
| `會議編號`／`會議主題`／`主題題目` | `META_FIELDS` | 欄標題欄位，不算角色 |
| `即席題目`／`公告`／`上一場最佳`／`來賓` | `tableTopicsQuestion`／`announcement`／`lastBest`／`guests` | 每場的文字欄位，可多行；矩陣沒有這幾列，以隱藏欄位寫入 |
| 分會自訂角色的中文名或英文名 | `customRoles[id]` | 見「分會自訂角色」 |
| `單元號N`（`PM 4-1`） | `speeches[N].pathwayCode` + `pathwayLevel` | 一格拆成兩個欄位；前兩碼要在 PATHWAYS 清單裡才當作路徑代碼。落在演講者底下的「學習路徑／路徑等級」下拉列；`4-1` 這種非 `L1`–`L5` 的等級落在「其他／自訂」文字框 |
| `單元N` | `speeches[N].pathwayProject` | 落在「專案名稱」下拉列；中英文專案名都認得，不在目錄裡的文字落在「其他／自訂」文字框 |
| `標題N` | `speeches[N].title` | 矩陣沒有這一列，以隱藏欄位寫入（預覽會告知數量） |
| `特別單元`／`無法參加的成員` | — | 不是角色欄位，不匯入；預覽會列出原因 |

**沒有年份的日期**被當成同一季、由左到右排：第一個日期取離今天最近的那一年，之後只要日期往回走（`12/12` → `01/09`）就跨到下一年。

**英文列名**（生橋的表）：`Toastmaster(s) of the Day`→總主持人、`Timer`、`Ah Counter`、`Variety Session`→多元單元主持人、`Speaker #N`→演講者 N、`Table Topics Session`／`Table Topics Master`、`Individual Evaluator #N`→個別講評員 N、`Language Evaluator`、`General Evaluator`、`Evaluator's Evaluator`→講評員講評、`Meeting No.`、`Meeting Theme`、`Theme Question`、`Table Topics Question`→即席題目、`Announcement(s)`→公告、`The BEST ON`→上一場最佳、`Guests`／`The GUESTS ON`→來賓。不分大小寫，`-` 視同空白。`Workshop`、`ESP` 這類列要在分會設定加成自訂角色才會匯入；`備註`、請假名單這類列不是角色，預覽會列在「沒匯入的列」，MCP 匯入的回報也會列出。`--` 跟 `NA` 一樣當作空白。

主題、講題這類文字欄位保留儲存格裡的換行（人名欄位仍合併成一行）。

人名比對：試算表寫的是 `Leah Kao 高莉雅`，而從下拉選單填的格子存的是 MemberAC 的正規形式 `Name, LEVEL`。對得上名冊就換成正規形式（這樣 `displayMember()` 才能雙語呈現），對不上就**原文保留**——來賓、他會會員本來就不在名冊裡。`NA`／`TBD`／`-` 這類佔位字一律視為空白。

**流程**：按工具列的「從 Google Sheet 匯入」（只有寫入權限 + 該分會有設網址時才出現）→ 日期範圍自動撐開到涵蓋整張表 → 預覽 modal → 確認後：

1. 試算表有、資料庫沒有的場次，用跟「＋」欄同一支 `POST /api/agendas` 建立（預設**跳過只有場次編號、沒有任何角色**的空欄位，可勾選一併建立）；
2. 其餘值全部放進 `draft` + `dirty`，也就是**一般的未儲存編輯**（黃底），確認無誤後按「儲存變更」才真的寫入。

預覽把「填入空格」與「**覆蓋既有**」分開算：一格目前已經有人、且與試算表不同時（多半是後來在這頁改過的），會逐格列出「哪場 · 哪個角色 · 舊值 → 新值」，而不是折進總數裡——只給一個數字的話，「補了一個空格」跟「把你剛改的人覆蓋掉」長得一模一樣。其餘會提示的還有：要新增哪幾場、幾格已相同、哪些名字比對不到名冊、哪些列沒匯入。

因此匯入沿用了既有的 merge 存檔：`saveAll()` 會重讀議程、只覆寫動過的欄位，**試算表的空白格一律略過**，表上沒有的角色（`receptionHost`、`welcomeTME`、`awardsPresenter`、`sharingFeedback`）完全不受影響。

### 人選輸入：下拉建議 + 可自由輸入

每格都是 `<input class="member-ac">`，由 `lib/memberAutocomplete.js` 提供下拉建議（↑↓ 選擇、Enter 確認、Esc 關閉），**同時可以直接打字**——來賓、代理人、`TBD` 都填得進去，下拉只是建議，不會限制輸入值。

- 建議名單來自 `/api/users`（僅 `active`），系統管理員依所選分會取用。
- 插入格式為 `姓名, 等級`，依**該場議程自己的 `data.lang`** 決定中文名或英文名（`data-ac-lang`）。

### 存檔是 merge-based

`PUT /api/agendas/{id}` 是 **full-replace**，所以存檔時：**重新讀取該場議程 → 只覆寫此頁真正改過的角色欄位 → 寫回**。這樣即使有人同時在議程產生器編輯同一場，也不會被舊資料覆蓋。（讀回的 `_clubId` 是編輯器用的提示欄位，寫回前會移除。）

### 介面行為

| 行為 | 說明 |
|------|------|
| 未儲存標示 | 改過的格子（含欄標題的例會主題）變黃底；該欄標題出現橘點；上方顯示未儲存項目數 |
| 欄標題欄位 | 場次編號 / 例會主題 / 主題題目平時看起來就是說明文字，hover / focus 才浮出輸入框，改完與角色一起儲存 |
| 已指派計數 | 每欄顯示 `已指派 / 該場角色數` |
| 額外名額 | 某場原本沒有的演講 / 講評名額，格子淡化並以 `＋` 提示：填入並儲存**會為該議程新增一列** |
| 未啟用多元單元 | 該場 `varietySession.enabled` 為 false **且該格仍是空的**時淡化提示；一旦填入主持人，儲存時 `roleSet()` 會**一併把該場的多元單元設為啟用**（否則排了主持人卻不會出現在議程上）。單向：清空主持人**不會**把單元關掉，那仍是議程編輯器的決定 |
| 日期範圍 | 以**例會日期**篩選要顯示的場次（起訖皆含），欄位由左至右由舊到新。預設為今天往前 2 個月 ～ 往後 3 個月——會往回抓，是因為分會最新一場議程往往已經過去，只看「未來」會開在空白畫面。快捷鍵：`←` / `→` 整段平移一個月，另有「近期 / 未來 / 今年 / 全部」。單邊留空即為不限。上限 40 欄，超過時提示縮小範圍（保留最新的場次） |
| 快捷鍵 | `Ctrl/Cmd + S` 儲存全部；有未儲存變更時離開頁面會提示 |
| 權限 | `club_member` 唯讀（欄位 disabled、寫入按鈕隱藏）；`club_admin` 以上可儲存 |

> 例會必須**先有議程**才會出現在此頁。要規劃新的一場，請先在「議程管理」頁按「新建議程」建立該場次（或用矩陣最右邊的「＋」）。

---

## 社群發文（`/social`）

把一場例會變成 Facebook / Instagram / Threads 的貼文：寫稿、配圖、依平台規則檢查，並直接發布。

LinkedIn 刻意不做——它的發布 API 卡在合作夥伴審核，做出一個按不下去的分頁只會誤導。

### 狀態：哪些真的發出去過

2026-09-11 第一次接上真實的 Meta App。**不要假設沒打勾的那幾行能用。**

| 路徑 | 狀態 |
|---|---|
| Facebook 純文字 | ✅ 實際發布成功 |
| Threads 純文字 | ✅ 實際發布成功 |
| Facebook 圖片（單張／多張）| ⚠️ 已寫完，未驗證 |
| Instagram（全部）| ⚠️ 已寫完，未驗證 |
| Threads 輪播 | ⚠️ 已寫完，未驗證 |
| 影片（三個平台）| ⚠️ 已寫完，未驗證 |
| 貼文分類與文案帶入例會資訊 | ✅ 實際產出過 |
| 海報版型（宣傳直式）| ✅ 實際產出過 |
| 海報版型（方形、回顧）| ⚠️ 已渲染確認，未實際發布 |

所有 Meta 相關的程式碼刻意集中在 `api/index.py` 的單一區塊，**失敗一律原樣透出 Meta 自己的錯誤訊息**，並補上**錯誤碼**與**失敗的步驟名**：

```
建立貼文容器：Meta 回應錯誤：Unsupported post request. Object with ID … [100/33]
```

方括號裡那組 `code/subcode` 才是可以拿去查的東西。只有散文訊息時查不到——「The requested resource does not exist」對應好幾種互不相干的成因。

### 兩條路：送審，或用開發模式

發文權限（`pages_manage_posts`、`instagram_content_publish`、`threads_content_publish`）是**綁在 App 上**送審的，所以有兩種走法：

- **各分會註冊自己的 App** → 在**開發模式**下就能發布到自己的粉專（把幹部加進該 App 的角色即可），**完全不用送審**。對小型分會這是唯一務實的路。
- **全站共用一個 App** → 你送審一次，所有分會只要點授權。

因此 App ID / Secret 是**每個分會各自填**（分會管理 → 社群），伺服器另有一組環境變數當 fallback，兩種都支援。

### 申請 Meta App（開發模式，不用送審）

以下以**開發模式**為準——單一分會自己用不需要送審。走全站共用 App 的路才需要送 App Review。

> Meta 開發者後台的選單名稱改版頻繁。若路徑跟畫面對不上，以畫面為準；不變的骨架是這四樣：**企業型 App、Facebook 登入、重新導向 URI、角色**。

#### 先決條件

- 一個 Facebook **粉絲專頁**（不是個人帳號），而且你是它的管理員
- 要發 IG 的話，還有兩個條件，見步驟 E

#### A. 建立 App

1. [developers.facebook.com](https://developers.facebook.com) → 「我的應用程式」→「建立應用程式」
2. 第一次用要先註冊為開發者（驗證手機／信箱）
3. 類型選 **「企業」（Business）**——只有這型給得到粉專與 IG 的發文權限
4. 填名稱（例如「企業家分會社群發文」）與聯絡信箱

#### B. 取得 App ID / Secret

「應用程式設定」→「基本資料」：**應用程式編號** = App ID，**應用程式密鑰** = App Secret（按「顯示」需再輸一次 FB 密碼）。

#### C. 網域、平台、重新導向 URI ← 三個欄位，兩個頁面

少任何一個都會被擋，而且三者的格式都不一樣。

**C-1「基本資料」頁**

1. 拉到頁面**最下方** →「＋ 新增平台」→ 選**網站** → 網址填 `https://<你的網域>/`
2. 回到頁面**上半部** →「**應用程式網域**」填 `<你的網域>`
3. 儲存變更

**順序不能顛倒**：沒有平台，應用程式網域存不起來。

**C-2「Facebook 登入 → 設定」頁**

「**有效的 OAuth 重新導向 URI**」填 `https://<你的網域>/club`。同一區塊的「用戶端 OAuth 登入」與「網路 OAuth 登入」要開啟。

| 欄位 | 在哪頁 | 格式 |
|---|---|---|
| 應用程式網域 | 基本資料（上半）| `example.vercel.app`（純網域）|
| 網站平台的網址 | 基本資料（最下方）| `https://example.vercel.app/` |
| 有效的 OAuth 重新導向 URI | Facebook 登入 → 設定 | `https://example.vercel.app/club` |

重新導向那一串不要用猜的——分會管理 →「社群」畫面上就印出來給你複製（由 `location.origin` 算出）。

漏掉 C-1 的症狀是授權頁顯示「**這個網址的網域未包含在應用程式的網域中**」。注意它講的是**應用程式網域**，不是重新導向 URI——這兩個是不同欄位，訊息很容易讓人去改錯的那一個。

#### D. 加上發文權限（使用案例）

企業型 App 預設只掛「商家專用 Facebook 登入」，而它**只管登入驗證，不含發文**。不加這步，授權頁會回：

```
Invalid Scopes: pages_manage_posts, instagram_content_publish
```

`Invalid` 不是拼錯，是「這個 App 沒有這個權限」。而且 Meta 會**直接把它丟掉**——就算按了同意，拿到的 token 也發不了文。

左側「**使用案例**」→「＋ 新增使用案例」：

| 使用案例 | 給你 |
|---|---|
| **管理粉絲專頁的所有內容** | `pages_manage_posts` |
| **管理 Instagram 的訊息和內容** | `instagram_content_publish` |
| **存取 Threads API** | `threads_content_publish`（見步驟 F）|

加完之後還要點該使用案例的「**✎ 自訂**」→「**權限**」→ 逐一按「**新增**」。**只把使用案例加進來、沒按權限的「新增」，一樣是 Invalid Scopes。**

核對 IG 的權限名稱剛好是 `instagram_content_publish`。若只提供 `instagram_business_content_publish`，那是 Instagram 原生登入的另一條路，跟本專案「用粉專 token 發 IG」的實作不相容。

開發模式下顯示「標準存取權」就夠了；「進階存取權」才要送審，那是給非 App 成員使用時才需要。

#### E. Instagram：把 IG 連到粉專

App 這邊不用設定，權限跟著粉專走。真正會卡住的是 IG 帳號本身，有兩個條件：

**1. 必須是專業帳號**

IG App → 個人檔案 → ☰ → 設定和隱私 → 帳號類型和工具 → 切換為專業帳號（商業或創作者）。個人帳號不會出現在授權清單裡。

**2. 必須連結到那個粉專** ← 最容易搞混的一步

Meta 有兩種「連結 Instagram」，名字很像，只有一種有用：

| | 連的是什麼 | 我們要的嗎 |
|---|---|---|
| **帳號中心**（Accounts Center）| IG 個人檔案 ↔ FB **個人**檔案 | ❌ 不是 |
| **粉專的「連結的帳號」** | IG **專業帳號** ↔ FB **粉絲專頁** | ✅ 是這個 |

只做了帳號中心那個，`instagram_business_account` 還是空的，程式一樣抓不到——因為程式是從**粉專**取 IG，不是直接取 IG：

```python
_fb("me/accounts", {"fields": "id,name,instagram_business_account{id,username}"})
```

做法（任一條都行）：

- Meta Business Suite → ⚙ 設定 → **Instagram 帳號** → 連結帳號
- 粉專 → 設定 → **連結的帳號** → Instagram
- IG App → 編輯個人檔案 → **粉絲專頁**

連好之後，那個 IG 才會出現在授權時的帳號清單裡。

#### F. Threads：獨立的一套，連 App ID 都不同

Threads 不共用 Facebook 登入。它有自己的授權入口（`threads.net`）、自己的 API host（`graph.threads.net`）、**自己的 App ID / Secret**，以及自己的測試人員名單。介面上因此是另一顆按鈕。

1. 使用案例 →「**存取 Threads API**」→ **✎ 自訂**
2. 拿 **Threads 應用程式編號 / 應用程式密鑰**——**這組跟步驟 B 的 Facebook App ID 不同**
3. 同一頁的「**重新導向回呼網址**」填 `https://<你的網域>/club`。這是 Threads 專屬欄位，跟 C-2 那份是兩回事
4. 「權限和功能」確認 `threads_basic`、`threads_content_publish` 已新增
5. 最下方「**用戶權杖產生器**」→「新增或移除 Threads 測試人員」→ 邀請要發文的 Threads 帳號
6. **那個帳號要自己接受邀請**：Threads → 設定 → 帳號 → **網站權限** → **邀請** → 接受

第 2 步填錯（把 Facebook 的 App ID 填進來）會得到 `Authorization Failed: No app ID was sent with the request`——那句話會讓你去找一個其實存在的參數。

第 6 步最容易漏，症狀是 `The user has not accepted the invite to test the app`。邀請不會有明顯通知，要自己走進那個選單找。

Threads 帳號必須是**公開**的，私人帳號拿不到權杖。

這兩組憑證在系統裡也是分開存的（`clubs.settings.threads_app_id` 與 `club_secrets.threads_app_secret`）。`_threads_app()` 讀它們，**刻意不回退到 Meta 那組**——回退不會讓它變得能用，只會把「你還沒填 Threads App ID」重新包裝成上面那句指向錯方向的話。

暫時不做 Threads 可以整段跳過，不影響 FB／IG。

#### G. 把幹部加進 App 角色 ← 開發模式的關鍵

「應用程式設定」→「角色」→ 新增**管理員／開發人員／測試人員**。

**沒有角色的人授權會失敗。** 所有要用這功能發文的幹部都要加進來，且他們得自己收 FB 通知去接受邀請。

**這份名單跟步驟 F 的 Threads 測試人員是兩張表**，Facebook 角色不涵蓋 Threads，反之亦然。**每年 7/1 交接時兩張都要更新。**

#### H. 回到系統連接

見下方「OAuth 流程」。填 App ID / Secret 需要伺服器已設定 `CREDENTIALS_SECRET_KEY`（secret 是加密存的，沒設會直接儲存失敗）。

#### I. 第一次驗證順序

**照複雜度遞增**測，一次只加一個變數。用測試貼文，不要拿真的例會宣傳來試：

1. **FB 純文字** — 一次 Graph 呼叫，最單純 ✅ 已驗證
2. **Threads 純文字** — 獨立 host，允許純文字 ✅ 已驗證
3. **FB 單圖 → FB 多圖** — 多圖形狀最不一樣（未發布照片 → `/feed`）
4. **Threads 多圖** — 走輪播，沒有轉檔等待
5. **Instagram** — 兩步式，**沒有媒體一定失敗**，這是規格不是 bug
6. **短影片，單一平台** — 先確認轉檔等待邏輯
7. **影片 + 多平台** — 最後測，最容易撞到時間預算

每步成功後到平台上眼睛確認，然後**手動刪掉**測試貼文。

> 測試時**每次換一句文案**。Threads 疑似會擋重複內容（未證實）：同一段文字發第二次失敗過，而 Facebook 不擋，於是看起來很像「兩個平台一起發就壞」。

#### 失敗訊息對照

| 訊息大意 | 缺什麼 |
|---|---|
| `這個網址的網域未包含在應用程式的網域中` | C-1：基本資料的「應用程式網域」＋網站平台 |
| `redirect_uri isn't an absolute URI` / `URL blocked` | C-2 沒做或填錯 |
| `Invalid Scopes: pages_manage_posts, …` | D：使用案例沒加，或加了但權限沒按「新增」|
| 提到 `pages_manage_posts` 未授予 | 授權的人在 App 沒有角色（步驟 G）|
| `not a business account` 之類 | IG 還是個人帳號，或沒連到粉專（步驟 E）|
| `No app ID was sent with the request` | Threads 填成了 Facebook 的 App ID（F-2）|
| `The user has not accepted the invite to test the app` | Threads 測試人員沒接受邀請（F-6）|
| token 失效／過期 | 長效 token 約 60 天到期（`club_social_accounts.expires_at` 有存），重新連接一次 |

### 三種貼文用途（`social_posts.kind`）

| | 用途 | 文案的寫法 | 有版型 |
|---|---|---|---|
| `promo` | 例會宣傳 | 邀請人來，現在式，結尾給一個低壓力的行動 | ✅ |
| `recap` | 例會回顧 | 記錄已經發生的那場，過去式，講現場細節 | ✅ |
| `other` | 其他 | 特殊活動、佈達，以使用者的補充指示為主 | — |

差別不是裝飾：宣傳要讀者到場，回顧告訴沒到的人錯過什麼，時態、行動呼籲、哪些事實重要全都從這裡分岔。所以三種各有一份文案指示（`_KIND_BRIEF`），不是同一個 prompt 加一句話。

`kind` 是欄位不是 JSONB 的鍵，因為它要被驗證、也會被列表用到。**新貼文預設是 `promo`**——分會最常寫的就是宣傳，而且那是護欄最有價值的一種。API 端的預設則是 `other`：那是給沒帶 `kind` 的請求用的，多半是這個分類存在之前寫的資料，把它們當成宣傳是猜測。

**宣傳缺日期、地址或入場費會被擋下**（`_KIND_REQUIRED`），訊息指名缺哪一個、去哪裡填。缺了還硬產，會得到一則看起來完成、實際上沒人能赴約的邀請。

### 受控生成：宣傳與回顧（整併自 PostGenerator）

`promo`（例會宣傳）與 `recap`（例會回顧）**綁定例會時**，文案改由受控引擎 `api/_postgen` 產生。這套引擎來自 D67 的 [post-generator](https://github.com/toastmasters-d67/post-generator)（作者 Asher，`4085048`），2026-11 整併進來，原系統退役、資料不搬。`other` 與沒綁定例會的貼文照舊走自由生成。

引擎守三條紅線：

1. **事實不經 AI**：日期、時間、地點、交通、費用、報名連結、人名、角色名稱由 renderer 直接從結構化資料印出；模型只寫開場、故事、角色亮點這些「可變段落」。模型在段落裡寫錯日期，資訊欄也不會跟著錯。
2. **固定元素不可刪改**：品牌定位句、固定 hashtag 逐字帶入。
3. **缺漏不補完**：必填事實缺了標成「[需由使用者提供]」並擋下；回顧文沒有亮點筆記的角色，AI 只寫中性的職責描述，而且會**指名列出**是哪幾位。

| 步驟 | 在哪裡 |
|---|---|
| 事實來源 | 議程（日期、時間、地點、主題、各角色）＋分會設定（入場費、交通、預設地點與時間）＋貼文品牌設定（報名連結）。回顧文的「下次例會」取同分會的下一份議程 |
| 生成 | `GenerationService`（`api/_postgen/service.py`），品質檢查沒過會重生一次 |
| 品質檢查 | 事實白名單（QC-01）、活動資訊（QC-03）、角色逐字比對（QC-04）、禁用詞（QC-05）、行動呼籲（QC-08）。`crit` 就擋下，不能核可。報名連結是選填，不在檢查範圍 |
| 各平台版本 | Facebook 是引擎的原生輸出；Instagram（連結改成「在個人簡介」）與 Threads（500 字內、只留標題鉤子與事實行）由 `renderers/social.py` **從同一份內容程式改寫**，不另外叫模型寫——另寫的版本沒有東西在檢查它的事實 |
| 存檔 | 伺服器直接存成 `social_posts` 一列，`review_state='pending'`，品質檢查結果放 `governance`。**這兩個欄位只有伺服器寫**，瀏覽器送來的一律不收 |
| 人工核可 | 編輯器的治理面板：幹部確認 AI 補寫的角色後按「核可」。被擋下的不能核可。**核可後改了文字（主文案或任一平台版本）會自動回到待核可**；只換圖片不會 |
| 發布與海報 | 未核可時發布（網頁與 MCP 的 `publish_post` 都在 `_run_publish_job` 擋）與 PPTX 海報都會被拒絕 |

**PPTX 海報**：設計師做的 `.pptx` 模板，程式只把 `{{HEADLINE}}`、`{{DATE}}`、`{{VENUE}}` 這類標記換成值（`api/_postgen/infrastructure/pptx/template_filler.py`），版面配色完全由模板決定。內建四個模板在 `api/_postgen/assets/templates/pptx/`；分會可以在「貼文品牌設定」上傳自己的（存 R2，表 `post_templates`），上傳時會檢查必要標記（`domain/template_tokens.py`）。回顧模板預留的角色頁不夠時會先合併未填滿的頁，還是不夠就**擋下並列出漏掉的人**。

**貼文品牌設定**（`/social` 右上角「貼文品牌設定・海報模板」，表 `club_post_prefs`）分三個分頁：基本資料（報名連結、定位句與即時預覽、固定 hashtag 與禁用詞的標籤編輯）、語氣與規則（字數計數、三個旋鈕附上實際送給模型的指示）、海報模板（拖曳上傳、上傳失敗的原因就地顯示、可用標記清單、每個模板都能下載當範本）。hashtag 與禁用詞有「系統預設／自訂」兩種狀態：存 `null` 是用預設，存 `[]` 是刻意不要。旋鈕說明與標記清單都由 API 從引擎取得（`tuningChoices`、`templateTokens`），前端不另抄一份。可設定的項目：報名連結（選填；沒填時貼文不印連結那一行，海報的 `{{REGISTER_URL}}` 留空）、品牌定位句、固定 hashtag、禁用詞、品牌語氣、宣傳／回顧各自的補充規則、情緒／長度／emoji 的預設值。分會名一律取自 `clubs`，不讓人打字——打錯會讓貼文署名成別的分會。

整併時對 PostGenerator 的改動（其餘照搬）：

- **多分會化**：原本寫死 Chill Hi High 的星期（一律印「（二）」）、預設時間、報名表單、hashtag 與預設語氣，改成依日期計算或讀分會設定。
- **本週問句改選填**：多數分會的議程沒有這一欄，照原本列為必填會擋下每一則宣傳。「主題缺英文」的警告（CHH 的雙語定位）拿掉。
- **找不到 prompt 檔改為報錯**：原本回空字串——整併時目錄層數一變，紅線規則整段安靜地從 prompt 裡消失。
- **不搬**：帳號／session、SQLite、它自己的 MCP 與 OAuth、金鑰加密（都用 EA 現有的）、「模板庫為空時程式畫圖」的舊路徑、規劃書列為零引用的骨架模組、議程文字解析。
- 模型呼叫走 EA 的 AI 帳號三層取用（個人 → 分會 → 伺服器），Claude 與 ChatGPT 都能用；測試與本機示範設 `LLM_FAKE=1` 用假模型。

### 例會資訊從哪裡來

三個欄位散在兩張表，而且其中兩個一度是拼不上的：

| 要的東西 | 實際存在哪 |
|---|---|
| 日期、時間 | `agendas.data.meetingDate` / `timeRange` |
| 地址 | `agendas.data.**venueInfo**`（不是 `venue`——那個鍵從來沒被寫過）|
| 入場費 | `clubs.fee` |

`_meeting_fields()` 把它們收齊，`_meeting_brief()`（餵給文案模型）與 `GET /api/meeting-fields`（餵給版型）共用同一份。**文案和海報因此不可能對同一場例會講出不同的時間地點。**

### 海報版型（`lib/postTemplates.js`）

宣傳與回顧可以把例會資訊合成到圖上。目前三個版面：宣傳直式 4:5、宣傳方形 1:1、回顧直式 4:5。

**日期、地址、入場費一律由程式疊成真實文字，不寫進生圖提示詞。** 影像模型畫中文會壞——扭曲、錯字、假字——而生圖視窗的範例自己就寫著「不要有文字」。一張以承載資訊為目的的圖，不能把資訊交給會寫錯字的東西。

分工因此是：**模型（或照片、或 PowerPoint 匯出的 PNG）給插圖，版型給事實。**

合成在**瀏覽器的 canvas 2D** 上做，不是伺服器產圖：

- 中文字型已經在瀏覽器裡，不必打包，也不會變豆腐字
- 沒有 Vercel 跑不動的轉檔器（LibreOffice 之類）卡在路徑上
- 產出的 PNG 走既有的 R2 上傳，發布管線一行都不用改
- **預覽和輸出是同一個 `drawTemplate`、同一張 canvas**，畫面上確認的東西跟上傳的位元組一致

幾個版面上的決定，都是量出來而不是猜的：

- **插圖填滿版位、裁掉溢出**，而不是 contain。方形的圖放進較寬的版位時，contain 會在左右各留一條白，讀起來是「一個洞裡有張小圖」。
- **裁切往上偏**（`anchorY` 0.38）。人臉幾乎都在中線以上；置中裁切上下各切一樣多，正好是會把人頭切掉的那一種。
- **插圖不會比高度的 1.7 倍更寬**（`MAX_ART_RATIO`）。方形版的版位本來就矮，無限制填滿會把它壓成一條橫幅、裁掉超過一半高度。
- **沒有插圖時主題字放大並置中**，不留一塊空白。那塊空白讀起來像「圖沒載出來」而不是「這張本來就沒有圖」，而它會出現在成品上。
- **插圖本身已含標題時可以勾掉標題**。PowerPoint／Canva 匯出的完稿通常需要，照片和 AI 生圖不用——哪一種只有選圖的人知道。

Toastmasters 標誌從本站的 `/media/toastmasters_logo.png` 取，同源，所以不需要 `image-proxy` 也不會污染 canvas。插圖則來自 R2，**必須經過 `/api/image-proxy` 取成 blob 再進 canvas**——直接用公開網址會讓 canvas 被污染，`toBlob()` 就會拋錯。

### 生圖可以直接產出海報

生圖視窗有一個選項（宣傳／回顧且已綁定例會時預設開啟）：**產生後直接套成海報，只加入合成後那一張**，不另外留原圖。

這不只是省一個步驟。原本第二步靠人記得；忘了就發出一張沒有日期、地址、入場費的圖，而那正是宣傳貼文唯一非有不可的東西。

三個防呆：例會資料**在送出生圖之前**就讀（填不出來應該在付錢前失敗）；合成失敗仍然保留原圖（那張已經付過錢）；合成期間保留等待中的縮圖（工作確實還沒結束）。

### 附件的順序就是發布順序

`social_posts.images` 的陣列順序即各平台的發布順序，**第一個是輪播封面**——多數人唯一會看到的那張。縮圖上有 ◀ ▶ 可以調整，第一個標示「封面」。

### 平台差異寫在哪

`lib/socialPlatforms.json` 是唯一一份：字數上限、要不要媒體、影片與多媒體的規則、內文連結能不能點。編輯器的計數器、警告、發布視窗的可勾選狀態（`lib/socialPlatforms.js`）、後端的平台清單與受控貼文改寫 IG／Threads 版本時的字數上限（`api/_postgen/renderers/social.py`）全部讀它——和 `meetingRoles.json` 同一個做法，Vercel 用 `includeFiles`、VM 的 `Dockerfile.api` 用 `COPY` 帶進後端。後端另有一份**散文版**的規則（`api/index.py` 的 `_PLATFORM_BRIEF`）餵給寫文案的模型，那是給模型的指示，不是拿來比對的數字。

| | 字數上限 | 一定要媒體 | 影片 | 多個媒體 | 內文連結 |
|---|---|---|---|---|---|
| Facebook | 63206 | 否 | 1 支，**不能和圖片混放** | 多圖可 | 可點 |
| Instagram | 2200 | **是** | 可，單支發成 **Reels** | 輪播上限 **10** | **不可點** |
| Threads | 500 | 否 | 可 | 輪播上限 **20** | 可點 |

Facebook 那條不是偷懶：Page 貼文就是「一支影片」**或**「若干張圖」，`/videos` 也只吃一個檔案。硬要合併只能悄悄丟掉東西，所以選擇在發布前擋下來並說明要分成兩則。

hashtag 沒有特殊處理——就是文案的一部分，**算在字數裡**。AI 產文案時會依平台調整數量（FB 2–3 個、IG 5–10 個、Threads 1–2 個）。

「FB 發了 IG 會不會跟著發」——不會。Meta 內建的跨平台分享只有 `IG → FB` 方向有自動開關；這裡是分別呼叫各自的 API，**你勾哪些平台就發哪些**。若同時開著 Meta 的跨平台分享，IG 會出現兩則重複貼文。

### AI 帳號：個人 → 分會 → 伺服器，三層取用

金鑰的取用順序是 **你自己的 → 分會共用的 → 伺服器的**：

| 層級 | 存哪 | 誰設定 |
|---|---|---|
| 個人 | `user_ai_credentials` | 每個使用者自己 |
| 分會共用 | `club_secrets`（`ai_openai` / `ai_anthropic`）| 幹部 |
| 伺服器 | 環境變數 `ANTHROPIC_API_KEY` | 只有 Anthropic 有，OpenAI 沒有退路 |

**個人優先**才是允許兩層並存的意義：連了自己金鑰的人，是明確表示要用自己的帳號計費，分會之後設了一組不該把那件事悄悄接管過去。分會那組是地板，讓新幹部第一天就能產文案，不必先去註冊——對一個每年 7/1 交接的幹部群，這是「工具能用」與「每年重新辦一次帳號」的差別。

分會金鑰放在 `club_secrets`，那張表本來就是 Meta 憑證的 name/value 儲存、用同一把 Fernet 主密鑰，所以共用帳號**不需要 migration**。只有幹部看得到與設定得了那一區，因為花的是分會的錢。

`GET /api/me/ai-credentials` 會多回一個 `clubHint`：瀏覽器看不到分會那組存不存在，少了它，「未連接」這個標籤會同時代表三種結果——會用分會的、會用伺服器的、和根本不能用。

三條規則：

- **加密後才進資料庫**。欄位叫 `key_cipher` 而不是 `key`，存的是 Fernet token。主密鑰讀環境變數 `CREDENTIALS_SECRET_KEY`，**沒有預設值也沒有 fallback**——沒設定就儲存失敗，不會默默以明文落地。用 `openssl rand -base64 32` 產一組。
- **金鑰不會再回到瀏覽器**。`GET /api/me/ai-credentials` 只回傳末四碼與「已連接」布林值。
- **計費走上面那條順序**。文案可在產生視窗裡選 Claude 或 ChatGPT；生圖只走 OpenAI，而且**沒有伺服器退路**（沒有伺服器 OpenAI 帳號可以花）。

### 模型也可以選，預設一律最便宜的

兩家各三個（`COPY_MODELS`），生圖三個（`IMAGE_MODELS`），由 `GET /api/ai-models` 出給前端，瀏覽器不會提供伺服器會拒絕的選項。

清單**依價格由低到高排**方便比價；**預設是哪一個由 `default` 旗標決定，不靠排序**——顯示順序與預設值回答的是不同問題，綁在一起就會有一個被另一個悄悄改掉。目前 Claude 預設 Opus 5.5、ChatGPT 預設最省的、生圖預設最省的。

文案一律以**強制工具呼叫**取回結構化結果，API 不允許它與 extended thinking 同時開，所以不論選哪個模型都不開 thinking。

生圖另外可選**品質**（low／medium／high／auto，預設 low）。不指定時 OpenAI 用 `auto`，等於由模型決定品質，也就等於由模型決定你付多少——`gpt-image-1` 的 low 與 high 相差約 15 倍。選 `auto` 時不送這個參數，因為那本來就是 API 的預設，明寫只是多冒一次「某個模型不認得它」的風險。

輪換 `CREDENTIALS_SECRET_KEY` 會讓既有金鑰解不開——此時 `_open()` 回一個「請重新設定」的錯誤，而不是丟出無意義的例外。

**呼叫模型的程式只有一份**：受控引擎的 `api/_postgen/infrastructure/llm`（`AnthropicClient`、`OpenAIClient`）。自由生成（`other` 或沒綁例會）也走它（`_write_copy`），兩家拿到**完全相同**的 system prompt、使用者輸入與 schema（當成強制的工具呼叫），回傳同一個 dict。各家 SDK 的錯誤、截斷（撞到 `max_tokens`）與拒答都在那裡轉成中文訊息，整併前 EA 自己也有一套，已經拿掉。

- **Claude**：Messages API + `tool_choice` 指定工具。
- **ChatGPT**：`chat.completions` + `tool_choice` 指定 function。

**模型由使用者在產生視窗裡選**，兩家各三個（`COPY_MODELS`），清單依價格由低到高排，方便比價；預設是哪一個則由 `default` 旗標決定，不靠排序——顯示順序與預設值回答的是不同問題，綁在一起就會有一個被另一個悄悄改掉。目前 Claude 預設 Opus 5.5、ChatGPT 預設 GPT-6 Luna、生圖預設 GPT-Image 1 mini。

兩邊都用 structured output，所以一次就吐出主文案與各平台版本，不用解析散文。生圖用 OpenAI `gpt-image-1`，產生後直接進 R2 只回公開 URL——**IG 與 Threads 只能發布平台抓得到的公開圖片**，所以這一步 Phase 1 也用得上。

### 生圖是「工作」不是「請求」

生圖動輒數十秒，把瀏覽器掛在一條 HTTP 回應上是錯的形狀：闔上筆電就丟掉一張 OpenAI 已經收過錢的圖。所以**擁有結果的是 `ai_jobs` 的那一列，不是那個回應**：

1. `POST /api/ai-jobs` 建立 `queued` 列，**立刻**回傳 id；
2. 前端 `POST /api/ai-jobs/{id}/run` 但**不 await**（這才是那條長請求）；
3. 前端每 2 秒輪詢 `GET /api/ai-jobs/{id}`，圖片區出現一格虛線佔位 + spinner + 已等秒數，這段期間**文案照樣可以編輯**。

`/run` 用一次 `UPDATE ... WHERE status='queued'` 做原子認領，重複點擊或重試不會跟 OpenAI 買第二張圖。輪詢時若發現某列卡在 `running` 超過 5 分鐘（負責執行的 invocation 被砍掉了），會就地標成失敗，而不是讓前端無限轉圈。圖片完成時會比對貼文物件的 identity，避免落到使用者中途切換過去的另一則貼文上。

**這個做法沒有把工作移出請求**：serverless 上沒有常駐 worker，`/run` 仍然得在函式的 `maxDuration`（`vercel.json` 設為 60 秒）內跑完。換到的是瀏覽器不再與它綁死、斷線不遺失結果、以及等待期間介面不凍結。真正的背景執行需要 Vercel 以外的 worker。

### 憑證放哪，以及為什麼分兩種

| 東西 | 存哪 | 範圍 | 為什麼 |
|---|---|---|---|
| AI API 金鑰 | `user_ai_credentials` | **每個使用者** | 是個人帳號在計費 |
| Meta App Secret | `club_secrets` | **每個分會** | App 是分會註冊的 |
| Page / IG / Threads Token | `club_social_accounts` | **每個分會** | 粉專是分會資產——會長授權後，教育副會長也要能發 |

三者都用同一組 `_seal()` / `_open()`（Fernet，主密鑰 `CREDENTIALS_SECRET_KEY`）加密，也都套用同一條規則：**存進去之後不再回傳給瀏覽器**，UI 只看得到末四碼。

Meta App Secret **刻意不放進 `clubs.settings`**：`GET /api/clubs` 是**公開、免登入**的端點（註冊表單要讀），任何進到那個 JSONB 的東西等同全世界可讀。`meta_app_id` 不算機密所以留在 settings，secret 走獨立資料表。

### OAuth 流程

1. 分會管理 →「社群」→ 填 App ID / Secret → 按「連接 Facebook / Instagram」
2. 前端先存設定，再跟後端要授權網址，跳轉到 Meta
3. Meta 導回 `<你的網域>/club`，頁面接住 `?code=`，換成長效 token
4. 列出該帳號管理的粉專讓你挑一個 → 存下 Page token（IG 用同一個 Page token 授權）
5. Threads 是**另一顆按鈕**：獨立的授權入口（`threads.net`）、獨立的 API host（`graph.threads.net`）、**獨立的 App ID / Secret**，以及獨立的重新導向網址欄位

設定畫面因此有**兩組** App 憑證欄位，不是一組。`_meta_app()` 與 `_threads_app()` 各讀各的，後者不回退到前者——見步驟 F。

重新導向網址同樣是兩份，`<你的網域>/club` 兩邊都要填。畫面上有把這串印出來給你複製。

IG 的取得方式是**從粉專身上取**（`instagram_business_account`），不是直接取 IG 帳號。所以 IG 沒有連結到那個粉專時，授權再多次也拿不到——見步驟 E。

### 發布

走跟生圖同一套 `ai_jobs` 管線——每個平台都是好幾次連續的 Graph 呼叫，所以前端輪詢 job 而不是掛著長請求。

三個平台形狀都不同：

| | 純文字 | 單圖 | 多圖 | 影片 |
|---|---|---|---|---|
| Facebook | `/feed` | `/photos` | 未發布照片 → `attached_media` 串到 `/feed` | `/videos` + `file_url` |
| Instagram | 拒收 | 容器 → 發布 | 子容器 → `CAROUSEL` → 發布 | 單支是 **REELS** 容器 |
| Threads | `media_type=TEXT` | `IMAGE` | 子容器 → `CAROUSEL` → 發布 | `media_type=VIDEO` |

三者都只吃**檔案 URL**、不吃位元組——這就是為什麼所有圖片和影片都先進 R2。

**影片多一段等待**：容器被接受不代表可以發布，Meta 轉檔完成（`FINISHED`）之前 `media_publish` 與 `threads_publish` 都會失敗。所以有影片時會輪詢容器狀態；**只有影片會輪詢**，圖片容器建立當下就緒，多一次往返只會拖慢本來就能用的路徑。Facebook 沒有這段——它接收後自己轉檔，貼文晚點才出現。

轉檔等待是**整個工作共用一份 40 秒預算**（`_MEDIA_READY_BUDGET`），不是每個平台各一份。各等各的會超過 `vercel.json` 的 `maxDuration`，invocation 被砍掉的話，連「哪些平台已經成功發布」的紀錄都會一起消失——那比等不到更糟。超時時該則**並未發布**，重試不會變成兩則。

> 長影片或同時發多個平台很可能撞到這個上限。真正的解法是把 `maxDuration` 調高（Vercel Hobby 上限就是 60 秒，Pro 可到 300），不是把預算調大。

附件的種類由**上傳當下記下的 `type`** 決定，副檔名只是舊資料的退路（`_media_kind`）。JSONB 欄位仍叫 `images` 雖然它現在也放影片：改名要一次 migration，而它換不到 `type` 沒說清楚的事。

**單一平台失敗不會中斷其他平台**：Instagram 失敗不構成把 Facebook 那則收回的理由，所以結果是逐平台收集後一起回報。發布成功的連結存在 `social_posts.published`，編輯器會列出來，讓「要不要再發一次」是個知情的選擇。

### 編輯器

左側草稿清單，右側編輯區：標題／狀態（草稿・待發布・已發布）／綁定例會 → AI 產生文案 → 主文案 → 各平台分頁（可各自關閉、即時字數、規則警告、一鍵複製）→ 圖片（手動上傳或 AI 生圖）。綁定例會之後，AI 會讀那場議程的日期、主題、講者、題目、單元當素材，不會自己編造沒給的資訊。

## Email 行銷（`/email`）

寫信給會員與來賓，用各分會自己的 Microsoft 365 信箱寄出。分會管理員以上。

- **內容是區塊，不是 HTML**（標題、文字、圖片、按鈕、例會資訊、講者、分隔線）。`api/_mail.py` 的 `clean_blocks` 決定有哪些區塊，`render` 把它們轉成信件 HTML 與純文字版；編輯頁的預覽也是呼叫同一支，所以看到的就是寄出的。版面用表格與行內樣式，因為 Windows 版 Outlook 用 Word 排版。新增一種區塊：改 `clean_block`、`render`，以及 `app/email/EmailEditor.js` 的 `KINDS` 與 `BlockForm`。
- **起點**：邀請／回顧／電子報範本（可帶入例會的主題、時間、地點、講者）、社群貼文（待核可或已退回的不能用）、複製舊信。AI 文案沿用社群發文的受控流程：在 `/social` 產生並核可後，用「用社群貼文」轉成信。範本裡的「（請填寫…）」沒改掉就不能寄。
- **收件人**：會員直接讀 `users.email`；來賓在 `email_contacts`，可用標籤篩選。加入來賓要勾選「同意收到」。
- **退訂**：`email_suppressions` 是獨立的表，刪除或重新匯入來賓都不會讓退訂的人再收到信。每封寄出前會再查一次。信裡的退訂連結免登入，打開後要按一次按鈕（信箱的掃描程式會自動打開連結）；標頭另有 RFC 8058 一鍵退訂。寄過的信不能刪除，因為退訂連結要靠它。
- **寄送前確認**：`preflight` 回傳人數、問題與 `confirm` 代碼；`send` 要帶回同一個代碼，內容或名單在確認後變動就會被拒絕。
- **佇列**：按下寄出時為每位收件人建一列 `email_recipients`，背景執行緒（`_mail_worker`）一封一封寄，間隔 2.1 秒（Microsoft 365 每個信箱每分鐘 30 封）。寄之前先在資料庫標成 `sending`；連線中斷或伺服器在途中重啟，結果不明的標成 `unknown`，**不會自動重寄**。設定或權限錯誤會暫停整封信，修好後按「繼續寄送」。
- **寄件人名稱固定是分會名稱**，不能自訂；分會改名時也不能用其他分會的名稱，避免互相冒名。（`club_email_settings.sender_name` 已不使用）
- **沒有寄件信箱的分會不能使用**：`/email` 只顯示寄件設定，API 與 MCP 也不能建立或修改信件、名單（403）。設定好信箱就開放。
- **只有長駐的站台能寄**（樹莓派）。Vercel 上只能編輯。本機設了 `MAIL_*` 而資料庫指到正式庫時，本機也會開始寄正式的信，請避免。
- **成效**：點擊經過 `/api/email/c/{token}/{n}`，只會轉到那封信裡的第 n 個連結。不追蹤開信。退信會寄到分會的寄件信箱，系統不讀。

### 設定 Microsoft 365

1. Entra 系統管理中心另外註冊一個 App（只限這個租戶，**不要和登入用的共用**），建立用戶端密碼。密碼會過期，到期前要更新 `.env`。
2. **不要**在「API 權限」加 `Mail.Send` 應用程式權限：那會允許它用租戶裡任何信箱寄信。改在 Exchange Online 限定信箱：

```powershell
Connect-ExchangeOnline
# 兩個 ID 都從「企業應用程式」頁複製（不是「應用程式註冊」頁的物件識別碼）
New-ServicePrincipal -AppId <應用程式識別碼> -ObjectId <企業應用程式的物件識別碼> -DisplayName "Club Mail"
# 每個分會的寄件信箱做一次
Set-Mailbox club@example.org -CustomAttribute1 "ClubMail"
New-ManagementScope -Name "Club Mail Senders" -RecipientRestrictionFilter "CustomAttribute1 -eq 'ClubMail'"
# 共用信箱如果都是分會用的，上面兩行可以改成這行，新信箱會自動納入：
# New-ManagementScope -Name "Club Mail Senders" -RecipientRestrictionFilter "RecipientTypeDetails -eq 'SharedMailbox'"
New-ManagementRoleAssignment -App <企業應用程式的物件識別碼> -Role "Application Mail.Send" -CustomResourceScope "Club Mail Senders"
# 應該看到 InScope = True；換一個不該開放的信箱應該是 False
Test-ServicePrincipalAuthorization -Identity <企業應用程式的物件識別碼> -Resource club@example.org
```

3. 樹莓派的 `.env` 填 `MAIL_TENANT_ID`、`MAIL_CLIENT_ID`、`MAIL_CLIENT_SECRET`、`MAIL_SENDER_DOMAIN`，重建 api 容器。權限生效可能要等 30 分鐘到 2 小時。
4. 網域的 DNS 要有 SPF、DKIM（Microsoft 365 Defender 裡啟用）與 DMARC，否則容易進垃圾信。
5. 分會管理員在 `/email` 的「寄件設定」填自己分會的信箱，輸入寄到那個信箱的 6 位數驗證碼就設定完成（15 分鐘內有效、最多試 5 次），再寄一封測試信。能收到驗證碼才能設定，所以不能冒用別的分會。系統管理員可以不經驗證碼直接指定。
6. 忘記密碼與註冊驗證信（見「用 Email 重設密碼與驗證註冊」）另用一個系統信箱，例如 `noreply@…`：同樣加上 `ClubMail` 標記，填進 `MAIL_SYSTEM_SENDER`。

## 用 Email 重設密碼與驗證註冊

需要上面的 Microsoft 365 設定加上 `MAIL_SYSTEM_SENDER`；沒設定時登入頁不提供信箱驗證，忘記密碼會請使用者找分會管理員。

- **忘記密碼**：在登入頁輸入帳號或 Email，信寄到 `users.email`，連結 1 小時內有效。不論帳號存不存在，回應都一樣。帳號沒有登記 Email 就不會寄。
- **註冊的第二種審核方式**：選「信箱驗證」，填 `SIGNUP_EMAIL_DOMAIN`（預設 `toastmasters.org.tw`）的信箱並選分會。打開信中連結（24 小時內有效）、設定密碼後帳號直接啟用，以一般會員加入所選分會。驗證前是普通的 `pending` 帳號，管理員仍可批准或拒絕。
- **密碼在連結頁才設定**，不在註冊表單：冒用別人信箱註冊的人拿不到密碼，信箱主人誤按也不會替對方啟用帳號。
- 連結只能用一次，資料庫（`account_tokens`）只存雜湊值。打開連結不會改變任何東西，信箱的掃描程式點了也沒關係。未驗證的地址放在 `users.verify_email`，驗證後才寫進 `users.email`。
- 重設後，那個帳號先前的網頁登入全部失效（`users.sessions_from`）。已授權的 MCP 連線不受影響。
- 同一信箱每分鐘 1 封、每小時 5 封；每種信全站每小時 200 封。
- 因為重設信寄到 `users.email`，分會管理員不能修改其他管理員的 Email。

---

## Pathways 路徑管理（`/pathways`）

議程編輯器與角色安排頁的「學習路徑／等級／專案名稱」下拉選單，資料都來自 DB（migration `0013`），由系統管理員在 `/pathways` 維護，Toastmasters 調整 Pathways 時不用改程式。

| 資料表 | 內容 |
|------|------|
| `pathways` | 路徑代碼（主鍵）、中英名稱、是否已停用（legacy）、排序 |
| `pathway_projects` | 專案中英名稱、建議時長（`duration`）、演講目標中文（`objectives`，migration `0025`）與英文（`objectives_en`，`0027`）、排序 |
| `pathway_required` | 每條路徑各級的必修專案（第 1 級、指導計畫、回顧路徑都明列，程式不預設任何規則） |
| `pathway_electives` | 各級選修清單，所有路徑共用；某專案若是該路徑的必修，就不會出現在該路徑的選修選單 |
| `pathway_education` | 各級可選的教育系列簡報（migration `0030`），所有現行路徑共用 |
| `pathway_level_roles` | 各級須擔任的會議角色（`0030`）：每列一項要求，擔任 `times` 次、`options`（`[{en, zh}]`）任選其一 |

- **全站共用**：目錄不分分會，只有 `system_admin` 能改。前端 `lib/pathways.js` 在頁面初始化時 `loadPathways()` 取一次，之後同步讀取。
- **整份存檔**：編輯頁把整份目錄當草稿，`PUT /api/pathways` 在一個 transaction 裡整份取代，不會存到一半。
- **議程存英文名稱**：`speeches[].pathwayProject` 存的是專案**英文名稱**（不是 id，因為這個欄位也放自由備註），印出時依議程語言顯示中文或英文。在管理頁改了既有專案的名稱，存檔時會把所有議程裡的舊名稱（含舊中文名）一併改成新英文名稱。
- **路徑代碼建立後不可改**：議程以代碼記錄路徑；要換代碼請新增路徑再刪除舊的，已存的舊代碼會落在「其他／自訂」文字框。
- **建議時長**：議程編輯器、角色安排頁（下拉與匯入）、MCP（`create_agenda`／`update_agenda`／`set_roles`／`import_roles_sheet`）換專案時，演講時長若是空白、預設的 `5'-7'`，或是上一個專案自動帶入的值，就換成新專案的建議時長（新專案沒有建議時長就回到 `5'-7'`）；手動改過的時長不動。規則在 `lib/pathways.js` 的 `suggestedDuration()`，後端 `_suggested_duration()` 是同一套。專案有好幾段或選項時，建議時長可以分行列點：這種不自動帶入，只在議程編輯器的時長欄下方提示。
- **演講目標**：Word 範本 `{{#演講}}` 迴圈裡的 `{{演講目標}}`，網頁議程版型不印。依該場演講的「演講語言」印中文（國語）或英文（英語），其中一種沒填就用另一種。初始內容取自官方講評表（中文：繁中講評表的「目的敘述」，`0026`；英文：英文 evaluation resource 的 Purpose Statement，`0027`）。
- **2025/10 Pathways 加強版**（`0030`，只適用非 legacy 的現行路徑）：
  - **教育系列簡報**：成功分會系列（SCS）、更佳講者系列（BSS）、卓越領導系列（LES）的簡報存成 `pathway_projects` 的一筆，`series` 欄標系列（一般專案是空字串），所以議程選用、中英文顯示、改名跟著改、建議時長（預設 `10'-15'`）都和專案一樣。第 3 級須 1 場 SCS，第 4 級 SCS、BSS 各 1 場，第 5 級 SCS、LES 各 1 場。議程與角色安排的專案選單在每級的必修、選修之後依系列列出；選了只在一個等級出現的簡報、等級還空著時，會自動帶入等級。
  - **會議角色**：每級開頭須擔任的角色，只能在進行該級期間擔任。目前只在 `/pathways` 的「會議角色」分頁維護與查閱，`lib/pathways.js` 的 `levelRoles()` 提供給日後的進度追蹤。
  - 初始資料取自官方 Pathways FAQ（Pathways Enhancements Q9–Q12）與 Toastmasters Magazine 2025/10〈Pathways Additions Arrive〉；BSS、LES 的講題清單官網需登入才看得到，種子用的是兩系列公開的模組名稱，請以 Base Camp 為準在管理頁核對。中文名稱是本系統自譯。
- **專案編號自動帶入**：議程編輯器與角色安排頁選了專案（或換路徑）時，等級自動寫成 `L1P2` 這種格式。官方沒有這種編號，這是分會慣例：必修依目錄順序、接著選修，`Reflect on Your Path` 固定是該級最後一個（L5P3）。第 3 級選修有兩篇，留 `L3` 讓使用者選 P2 或 P3；教育系列、自訂文字不編號；手動輸入的等級不會被改寫。規則在 `lib/pathways.js` 的 `suggestedLevel()`。MCP 與 Sheet 匯入照給的值存，不自動編號。
- **三個欄位都保留手動輸入**：學習路徑、等級、專案名稱都有「其他／自訂」選項，選了會出現文字框可自由輸入。目錄裡沒有的值（手動輸入的、Sheet 匯入的 `4-1`、已刪除的路徑）開啟時直接顯示在文字框裡，可繼續編輯，開啟議程不會改寫資料。

---

## Microsoft 帳號登入

登入頁有「使用 Microsoft 帳號登入」按鈕，**任何 Microsoft 帳號**都能用（公司／學校帳號或個人 Outlook、Hotmail 帳號）。帳號密碼登入照常保留。伺服器沒設 `MS_CLIENT_ID` / `MS_CLIENT_SECRET` 時按鈕不會出現。

### 流程

1. `/svc/auth/microsoft/start`（Next.js）產生 state、nonce、PKCE verifier，存進 10 分鐘的 httpOnly cookie，把瀏覽器導到 Microsoft（`common` 端點）。
2. Microsoft 導回 `/svc/auth/microsoft/callback`。這裡先比對 state，再請 FastAPI 用 client secret 換 code、驗證 id_token（簽章、`aud`、`iss` 必須對應 token 裡的 `tid`、nonce）。
3. 依下面的規則找到帳號後，設定跟密碼登入一樣的 `auth_token` cookie。

### id_token 怎麼對應到帳號

| 順序 | 條件 | 結果 |
|------|------|------|
| 1 | `users.ms_sub` 等於 token 的 `sub` | 登入該帳號。**第一次之後只看這條** |
| 2 | Email **經 Microsoft 驗證**，且等於某個還沒綁定的帳號的 `users.email`（不分大小寫） | 綁定（寫入 `ms_sub`）後登入 |
| 3 | 都對不到 | 進入申請表單：填中英文姓名、選分會，建立 `pending` 帳號（沒有密碼），等分會管理員審核 |

帳號是 `pending` 時一律顯示「尚待審核」，不會登入。

**為什麼要「經 Microsoft 驗證」**：`common` 端點接受任何租戶，任何人都能自己開一個租戶、在裡面把任意 Email 設給自己，id_token 的 `email` 就會帶著那個地址（即「nOAuth」帳號接管手法）。所以只在以下情況才拿 Email 去比對：

- **個人 Microsoft 帳號**（`tid` 為 `9188040d-6c67-4c5b-b112-36a304b66dad`）：Email 由 Microsoft 驗證過。
- **公司／學校帳號**且 token 帶 `xms_edov=true`：該租戶證明自己擁有這個網域。這個 claim **要在 App 註冊的「權杖設定」加上 optional claim 才會出現**，見下方設定步驟。

Email 沒有經過驗證的帳號照樣可以申請新帳號，但申請時不會帶入那個 Email。如果系統裡已經有人用那個 Email，會請對方先用帳號密碼登入，再到「設定」手動連結。

### 相關規則

- **Email 只能由管理員設定**（`/member` 編輯會員），使用者在「設定」頁只能看、不能改。如果自己能改，就可以把別人的 Email 填進自己的帳號，搶走對方第一次 Microsoft 登入的對應。第一次用經驗證的 Microsoft 帳號連結時，如果該帳號還沒有 Email，會自動帶入。
- **手動連結**：已登入的使用者在「設定 → 登入方式」按「連結 Microsoft 帳號」，不看 Email 直接綁定。一個 Microsoft 帳號只能綁一個使用者。
- **解除連結**：帳號沒有密碼時不能解除，否則就沒辦法登入了。請先在「設定密碼」設一組。
- **沒有密碼的帳號**（從 Microsoft 申請來的）：`password_hash` 存空字串，帳號密碼登入一律失敗。到 `/change-password` 不用輸入舊密碼就能設定第一組密碼。管理員重設密碼也可以。

### 在 Microsoft Entra 註冊 App

1. [Entra 系統管理中心](https://entra.microsoft.com) → **應用程式** → **應用程式註冊** → **新增註冊**。
   - 名稱：隨意（使用者登入時會看到，例如「分會管理平台」）。
   - **支援的帳戶類型**：選「**任何組織目錄中的帳戶及個人 Microsoft 帳戶**」。
   - **重新導向 URI**：平台選 **Web**，填 `https://<你的網域>/svc/auth/microsoft/callback`。
2. 註冊完成後，「概觀」頁的 **應用程式 (用戶端) 識別碼** 就是 `MS_CLIENT_ID`。
3. **憑證及祕密** → **新增用戶端密碼** → 複製「**值**」（不是「祕密識別碼」），這就是 `MS_CLIENT_SECRET`。密碼會過期（最長 24 個月），到期前要換新的，並更新 Vercel 的環境變數。
4. **驗證** → 再加上其他要用的重新導向 URI：預覽站、本機 `http://localhost:3000/svc/auth/microsoft/callback`。每個 URI 都要完全一致，包含 http／https 和連接埠。
5. **權杖設定** → **新增選擇性宣告** → 權杖類型選 **ID** → 勾選 `email` 和 `xms_edov`。
6. **API 權限**：預設的 `User.Read` 就夠了（實際只用到 `openid profile email`）。
7. 把 `MS_CLIENT_ID`、`MS_CLIENT_SECRET` 設到 Vercel，然後 Redeploy。

> 某些公司租戶會禁止使用者自行同意第三方 App，那些使用者登入時會看到「需要管理員核准」。這是對方租戶的設定，只能請對方的 IT 核准，或改用帳號密碼登入。

---

## MCP：讓 AI 助理操作這個系統

Claude 之類的 MCP 客戶端可以直接連上這個站台：列例會、讀寫貼文草稿、產生文案，經使用者另外同意後也能發布。實作全部在 `api/index.py` 的「MCP」兩段。

### 連線方式

在 MCP 客戶端新增一個遠端（Streamable HTTP）伺服器，網址填：

```
https://<你的網域>/api/mcp
```

客戶端會自己走完 OAuth：讀 `/.well-known/...` → 把使用者帶到 `/oauth/authorize` 同意畫面（沒登入會先到 `/login`，登入後回到同意畫面）→ 換到 token。不需要事先在系統裡登記客戶端。

前提：伺服器有設 `MCP_TOKEN_SECRET`，資料庫已跑到 migration `0018`。

### 工具與 scope

| 工具 | scope | 說明 |
|------|-------|------|
| `whoami` | （不需要） | 目前操作 MCP 的身分：帳號、姓名、角色、所屬分會、客戶端，以及這個授權有／沒有哪些 scope。角色與分會是當下從 `users` 查的。任何有效 token 都能呼叫——它只讀呼叫者自己的資料 |
| `switch_club` | （不需要） | 屬於多個分會時，切換這個授權之後要操作的分會（記在 `oauth_refresh_tokens.active_club_id`），等同網站側邊欄的切換器。只能切到自己所屬的分會 |
| `list_clubs` | `posts:read` | 列出可操作的分會與 `club_id`（系統管理員看到全部；其他人看到自己所屬的分會、在各分會的角色與目前分會）。讓模型能把「Entrepreneur TM」這類名稱對應到 id |
| `list_meetings` | `posts:read` | 列出分會例會（最近的在前），回傳 `agendaId`，每筆標明所屬分會 |
| `get_meeting` | `posts:read` | 一場例會的日期、時間、地址、入場費、主題；缺宣傳必填欄位會指出 |
| `list_posts` | `posts:read` | 列出貼文草稿與已發布貼文 |
| `get_post` | `posts:read` | 一則貼文的完整內容（主文案、各平台版本、圖片、發布狀態）；受控貼文另有核可狀態與 `governance`（品質檢查、AI 補寫角色、回顧角色名單、海報照片） |
| `create_post` | `posts:write` | 建立草稿（`promo` / `recap` / `other`） |
| `update_post` | `posts:write` | 修改標題、文案、用途、狀態、綁定例會、各平台版本 |
| `generate_copy` | `ai:generate` | 用 AI 產生文案並存進貼文，**消耗呼叫者（或分會共用）的 AI 額度**。宣傳／回顧且綁定例會時走受控流程，結果是待核可的貼文。`model` 只收 `COPY_MODELS` 裡該 `provider` 的模型，給錯直接拒絕（不會默默換成預設模型計費） |
| `start_post` | `posts:write` | 受控貼文兩段式的第一步：回傳寫作規則、這場例會的資料與 `content_schema`，**由呼叫端自己的 AI 寫**，不花分會額度 |
| `submit_post` | `posts:write` | 交回 `content`；系統套事實與固定句、跑品質檢查，通過才存成待核可的貼文，沒過說明原因、不存 |
| `get_post_prefs` / `update_post_prefs` | `posts:read` / `posts:write` | 貼文品牌設定（報名連結、定位句、固定 hashtag、禁用詞、語氣、補充規則、預設旋鈕） |
| `list_post_templates` | `posts:read` | PPTX 海報模板（內建＋分會上傳） |
| `download_post_template` | `posts:read` | 一個海報模板的 `.pptx` 連結（內建的先複製到 R2），當設計新模板的起點 |
| `set_post_poster_photo` | `posts:write` | 替海報的一個照片框放照片或移除：`slot`（`PHOTO_HOST` 主持人照／`PHOTO_GROUP` 團體照）或 `role`（回顧角色姓名）。圖片來源同 `add_post_image`，存到 R2 的 `poster-photos/`，記在 `governance.posterPhotos`，**不加進貼文圖片、不會發布**。與網頁「海報照片」的上傳按鈕是同一份 |
| `make_post_poster` | `posts:write` | 已核可的受控貼文 → 可編輯 PPTX，回傳 R2 連結。未核可拒絕。不給 `photos`／`role_photos` 就用已存的海報照片；給了就取代。照片只收本分會上傳到 R2 的圖片 |
| `review_post` | `publish` | 核可／退回／改回待核可。與網頁同規則：擋下的不能核可、AI 補寫的角色要列在 `confirmed`。見下方說明 |
| `upload_post_template` / `update_post_template` / `delete_post_template` | `posts:write` | 上傳 `.pptx` 海報模板（與網頁同一個檢查，缺必要標記拒收，先檢查再存 R2）；改名稱、風格、啟用；刪除。內建模板不能改 |
| `publish_post` | `publish` | 發布到 Facebook／Instagram／Threads，**公開且無法透過本系統收回**。已發布過的平台會略過，要再發一則得帶 `republish: true` |
| `add_post_image` | `posts:write` | 把 AI 客戶端自己做的圖（或任何圖）加到貼文：`image`（ChatGPT 的檔案參數，`_meta["openai/fileParams"]`）、`image_url`（公開 https）或 `image_base64`。存到 R2，15 MB 上限，只收 JPG／PNG／WebP／GIF（看檔頭判斷，不信副檔名） |
| `remove_post_image` | `posts:write` | 依順序（從 1 開始）移除貼文的一張圖 |
| `generate_post_image` | `ai:generate` | 用平台的 OpenAI 生圖並加到貼文，與網頁「生圖」同一個函式（`_generate_image`），**消耗呼叫者（或分會共用）的 OpenAI 額度** |
| `get_agenda` | `posts:read` | 一份議程的完整 `data` |
| `create_agenda` | `agendas:write` | 建立議程。時間地點沿用該分會上一份議程（再退到分會設定）；同一天已有議程時拒絕並回傳既有 id。`import_roles: true` 從角色試算表帶入 |
| `update_agenda` | `agendas:write` | 只改有給的欄位；`speeches`／`evaluators` 依位置合併（`null` 表示該位置不變），刪減篇數用 `speech_count`／`evaluator_count`。`import_roles` 只補空白的角色，`overwrite_roles` 才覆蓋 |
| `delete_agenda` | `agendas:write` | 刪除議程，與 `DELETE /api/agendas/{id}` 同規則（分會管理員以上、只能刪自己分會）。綁定這場的貼文保留、改為未綁定（FK `ON DELETE SET NULL`），回覆會列出是哪幾則 |
| `export_agenda` | `posts:read` | 開始把議程輸出成 PDF／JPG（每頁一張）／可編輯的 Word（docx），回傳工作代碼。見下方「議程輸出」 |
| `get_agenda_export` | `posts:read` | 用工作代碼查輸出進度，完成後回傳 R2 公開連結 |
| `set_agenda_theme_image` | `agendas:write` | 設定（或 `clear` 移除）議程的主題圖 `themeImgUrl`，圖片來源同 `add_post_image`。只有 `standard`、`entrepreneur` 版型會顯示主題圖，其他版型直接拒絕 |
| `generate_agenda_theme_image` | `ai:generate` | 用平台 OpenAI 生成主題圖並套用；沒給 prompt 時依例會主題產生。版型不顯示主題圖時**先拒絕、不花錢** |
| `get_roles` | `posts:read` | 角色安排表：分會接下來（或指定範圍）每場已安排的角色 |
| `assign_roles` | `agendas:write` | 用角色安排頁的角色 id（`tme`、`speech2`、`evaluator1`…）安排一場的角色。人名比對會員名單改成名單寫法，版型沒有的角色略過，`""` 清空 |
| `import_roles_sheet` | `agendas:write` | 角色安排頁的「從 Google Sheet 匯入」，一次匯整個日期範圍。預設只補空白、不建立議程；`overwrite`、`create_missing` 開啟對應行為；只有會議編號的欄視為空檔跳過 |
| `list_members` | `posts:read` | 分會會員的中英文名與等級，安排角色時對照人名用。分會管理員以上另有帳號（配對名牌、活動用）；Email 要用 `list_accounts` |
| `get_club` | `posts:read` | 分會設定（只回傳議程用欄位；`meta_app_id` 等其他設定不回傳） |
| `update_club` | `clubs:write` | 修改分會欄位與版型設定，只改有給的；`settings` 給 `null` 刪除。**分會管理員以上，分會管理員只能改自己的分會**（與 `PUT /api/clubs/{id}` 同規則） |
| `create_club` | `clubs:write` | 建立分會。限系統管理員 |
| `set_club_image` | `clubs:write` | 更換 Logo、各 QR code、第二頁圖片。分會管理員以上，分會管理員只能改自己的分會 |
| `list_agenda_templates` | `posts:read` | 分會的議程版型（預設＋另外建立的），含 id、網頁版型與 Word 範本網址 |
| `save_agenda_template` / `delete_agenda_template` | `clubs:write` | 新增、修改（只改有給的）、刪除議程版型，與網頁「議程版型」同一個函式（`save_agenda_templates`）。Word 範本先過檢查才上傳。預設版型不能刪。分會管理員以上 |
| `set_word_template` | `clubs:write` | 上傳預設版型的 Word 議程範本（`file`／`file_url`／`file_base64`），伺服器檢查 `{{標記}}` 與迴圈是否成對，壞的拒收；`lang` 選中文場／英文場；`clear: true` 改回預設。目前的範本網址在 `get_club` 的 `settings.word_template_url(_en)`。分會管理員以上，分會管理員只能改自己的分會 |
| `set_custom_roles` | `clubs:write` | 整份取代分會自訂角色；帶原 `id` 才會保留已排的人。分會管理員以上，分會管理員只能改自己的分會 |
| `list_machines` | `posts:read` | 電子名牌機台與綁定的會員。分會管理員以上 |
| `pair_machine` / `update_machine` | `clubs:write` | 用配對碼綁定名牌；改名、換綁、解除綁定、停用／恢復（可帶 `reason`、`description`）。分會管理員以上 |
| `retire_machine` | `clubs:write` | 永久除役名牌。第一次呼叫只回傳要除役的機台，帶 `confirm_serial`（序號）才會執行。分會管理員以上 |
| `get_my_badge` / `update_my_badge` | `posts:read` / `clubs:write` | 使用者自己的名牌：查看、只改有給的欄位。任何會員 |
| `resend_badge` | `clubs:write` | 把名牌目前的內容再送一次。分會管理員以上 |
| `list_activities` / `get_activity` | `posts:read` | 活動抽人：活動清單；參加者、報到、組別、抽選結果。分會管理員以上 |
| `save_activity` / `save_activity_group` / `update_activity_people` | `clubs:write` | 新增、改名、開始／結束活動；組別；加入、報到、分組、移出（用帳號指定人）。分會管理員以上 |
| `delete_activity` | `clubs:write` | 第一次呼叫只回傳內容，帶 `confirm_name` 才刪除 |
| `draw_activity` | `clubs:write` | 抽一位讓名牌亮燈；重試帶同一個 `request_id` 不會重抽 |
| `get_pathways` / `update_pathways` | `posts:read` / `clubs:write` | Pathways 目錄；修改是合併有給的部分。修改限系統管理員 |
| `list_accounts` | `members:write` | 會員帳號、Email、審核狀態。分會管理員以上 |
| `create_members` / `update_member` / `approve_member` / `add_club_member` | `members:write` | 建立（隨機臨時密碼，首次登入強制更改）、修改、核准註冊、把現有帳號加進分會。與網頁同規則 |
| `remove_member` | `members:write` | 移除會員或拒絕註冊；帶 `confirm_username` 才執行 |
| `set_member_clubs` | `members:write` | 設定一個人所屬的全部分會。限系統管理員 |
| `list_emails` / `get_email` / `create_email` / `update_email` / `delete_email` | `email:write` | Email 行銷的信件，`blocks` 格式與編輯頁相同。分會管理員以上 |
| `list_email_contacts` / `save_email_contacts` / `delete_email_contact` / `email_settings` | `email:write` | 來賓名單與寄件設定（寄件信箱限系統管理員；分會管理員在網站用驗證碼設定） |
| `send_test_email` / `control_email` | `email:send` | 測試信（只能寄給自己或本分會會員）；暫停、繼續、停止、重寄失敗的人 |
| `send_email` | `email:send` | 第一次呼叫只回傳人數與確認碼，帶 `confirm` 才寄出或排程 |
| `delete_post` | `posts:write` | 從系統刪除一則貼文（草稿或已發布的都可以），與網頁的刪除相同。只刪系統紀錄，已發到社群平台上的貼文不受影響——本系統不管理發布之後的社群貼文 |

- **所有 scope 都公開宣告**（`scopes_supported` 與 401 挑戰都列出），所以客戶端會一起請求；但同意畫面上 `MCP_SENSITIVE_SCOPES`（`publish`、`email:send`、`members:write`）預設**不勾**，要使用者自己勾。客戶端沒指定 scope 時給 `MCP_DEFAULT_SCOPES`（不含這三個）。
  - 會影響別人或讀到個資的新工具要用**新的 scope**，不要掛在舊的底下，否則已授權的客戶端會在沒有人同意的情況下多出這些能力。
  - 刻意不提供 MCP 工具、只能在網頁做的：重設密碼、AI 金鑰、社群帳號連接、刪除分會。
  - `agendas:write`、`clubs:write` 是後來加的：在它之前授權的客戶端呼叫這些工具會收到 403 補授權挑戰。有些客戶端（例如 Codex）收到後不會自己帶使用者回同意畫面，重新加入伺服器也會沿用舊憑證——要在「設定 → 已授權的應用程式」撤銷舊授權，客戶端下次呼叫拿到 401 才會重新走授權。
- **分會管理工具只開放系統管理員**，與網頁一致（分會管理頁、`/api/clubs` 寫入都限 `system_admin`）。能改的欄位是分會管理頁會編輯的那些：分會本身的欄位，加上各版型 manifest（`lib/agendaTemplates.js` 的 `settings`）宣告的設定。`clubs.settings` 裡的其他鍵（Meta／Threads app id）屬於其他畫面，不讀也不寫。刪除分會沒有開放給 MCP。
- **角色安排工具**讀寫的就是 `agendas.data`（角色安排頁本來就沒有獨立的儲存），角色 id 與規則和頁面相同；`assign_roles` 只收角色欄位與場次／主題，日期、地點請用 `update_agenda`。
  - 早先的做法是連宣告都不宣告 `publish`、`tools/list` 也藏起 `publish_post`，結果模型看不到工具就不會呼叫，客戶端也不會請求這個 scope，同意畫面根本沒機會問——等於永遠拿不到。
- 請求的 scope 全都不認得時回 400（`openid`、`offline_access` 這類 OIDC 慣用 scope 除外，忽略即可）。
- **分會隔離**：`club_member` 與 `club_admin` 的 `club_id` 固定是自己的分會，帶別的一律 403；用 `post_id`／`agenda_id` 直接指也會先比對所屬分會。只有 `system_admin` 能跨分會，而它**不帶 `club_id` 時會拿到所有分會混在一起的結果**，所以清單每筆都標分會，工具說明也要求帶 `club_id`。
- **scope 只會收窄、不會放寬權限。** 每支工具底下照跑網頁版用的同一套 helper 與角色檢查（`_social_scope`、分會管理員限制）；`club_member` 拿到 `posts:write` 也一樣寫不了。
- `tools/list` **一律列出全部工具**，並帶 `annotations`（`readOnlyHint` / `destructiveHint` / `openWorldHint`），客戶端（例如 ChatGPT）據此決定哪些呼叫要先問使用者。呼叫沒 scope 的工具會收到 403 + `insufficient_scope` 挑戰，挑戰裡的 scope 是「現有的＋缺的」，客戶端補授權後不會掉掉原本的權限。
- **說明頁 `/mcp`** 的工具清單直接讀 `MCP_TOOLS`，新增工具會自動出現。新增時順手在 `_TOOL_SUMMARY` 寫一句給人看的說明、在 `_TOOL_GROUPS` 放進分組；需要一般會員或系統管理員權限的，也要更新 `_TOOL_MIN_ROLE`（它只是說明，實際權限仍由各工具裡的 `_officer_only`／`_system_admin_only` 決定）。
- 工具層級的失敗（找不到貼文、平台未連接、缺欄位）回 `isError: true` 的結果讓模型自行修正，不回 JSON-RPC 錯誤。
- **人工核可（`review_post`）掛在 `publish` scope**：同意畫面上預設不勾，要使用者自己勾；工具標成 `destructiveHint`，客戶端會先問使用者；說明要求助理先把全文與治理註記給使用者看、取得明確同意，AI 補寫的角色要逐一確認後放進 `confirmed`——規則與網頁的核可完全相同（同一個函式），品質檢查擋下的照樣不能核可。

### 授權伺服器的設計

| 項目 | 做法 |
|------|------|
| 客戶端註冊（CIMD） | **Client ID Metadata Documents**：`client_id` 本身是 https 網址，伺服器去抓、驗證 `client_id` 與網址相符、`redirect_uri` 在清單內。抓取限 https、**DNS 解析後**擋內部位址（私有、loopback、link-local 等）、**不跟隨轉址**、64 KB 上限、8 秒逾時。**探索文件不宣告支援**（`client_id_metadata_document_supported: false`）：ChatGPT 的中繼資料網址會對我們伺服器的抓取回 403，改讓客戶端走 DCR；仍主動送網址 client_id 的客戶端照常處理 |
| 客戶端註冊（DCR） | 給還不支援 CIMD 的客戶端（例如 Claude Desktop 的 connector）：`POST /api/oauth/register`（RFC 7591）。**不存資料表**：`client_id` 是 `dcr:` 加上用 `MCP_TOKEN_SECRET` 簽的 JWT，內含 redirect_uris 與名稱，改了就驗不過。redirect_uri 限 https，或 localhost 的 http（CLI 類客戶端）。任何人都能註冊、名稱可以亂取，所以同意畫面會另外顯示「授權後會導回哪個網域」 |
| PKCE | 必填，只收 `S256` |
| 授權碼 | 5 分鐘有效，只存 SHA-256 雜湊，`DELETE … RETURNING` 保證只能用一次 |
| access token | JWT（`MCP_TOKEN_SECRET` 簽），**1 小時**；`aud` 綁定 `https://<host>/api/mcp`，別的伺服器發的 token 一律拒絕 |
| refresh token | 只存雜湊（`oauth_refresh_tokens`），每一列就是一個「授權」，以固定的 `grant_id` 識別。**每次使用都輪換**：舊的作廢、發新的，有效期限從這次起再算 **60 天**（持續使用就不會過期，閒置 60 天才失效）。已輪換掉的舊 token 再被拿來用，代表有人複製了它，**整個授權直接撤銷** |
| 撤銷 | access token 帶 `grant` claim（授權的 `grant_id`），MCP 端點**每次呼叫都檢查該授權仍有效**，所以撤銷立即生效，不用等 access token 過期 |
| resource | 依 RFC 8707 檢查 `resource` 必須是本伺服器；客戶端沒帶（不少 OAuth 函式庫還不支援）時視為本伺服器 |
| 同意畫面 | `/oauth/*` 與 `/login` 帶 `X-Frame-Options: DENY` 與 `frame-ancestors 'none'`，不能被別的網站嵌在 iframe 裡誘導點擊 |
| 帳號狀態 | 換 token 與每次呼叫都會重查 `users`，帳號被刪或變回 `pending` 立即失效 |
| 網域 | resource URI 依請求的 host 算，不寫死：正式站、預覽站、本機各自獨立，token 不能跨站用。Vercel 會覆寫 `X-Forwarded-Host` 所以可信；部署到會轉傳客戶端標頭的平台時，設 `MCP_PUBLIC_ORIGIN` 寫死 |

### 協定

- **先驗授權，再看協定。** 沒帶有效 token 的請求一律回 401 加 `WWW-Authenticate`，不論內容是新版、舊版或空的。客戶端（以及 connector 的「檢查伺服器」）只能從 401 知道要去哪裡登入。
- **目前版本 `2026-07-28`**：單一 `POST /api/mcp`，沒有 session、沒有 `initialize`，每個請求在 `params._meta` 自帶 `protocolVersion` 與 `clientCapabilities`。`MCP-Protocol-Version`、`Mcp-Method`、`Mcp-Name` 標頭必須與內容一致，不一致回 `-32020`。
- **舊版 `2025-11-25` / `2025-06-18` / `2025-03-26`**（`_meta` 沒有 protocolVersion 時走這條）：支援 `initialize` 握手、`notifications/*`（回 202）、`ping`、`tools/list`、`tools/call`。版本看 `MCP-Protocol-Version` 標頭，沒帶就當 `2025-03-26`。**不發 `Mcp-Session-Id`**，舊版規格允許無狀態伺服器這樣做，所以一樣能跑在 serverless 上。回應一律是 JSON，不用 SSE。不支援 JSON-RPC 批次。
- `GET` / `DELETE /api/mcp` 回 405（沒有伺服器主動推送的串流，也沒有 session 可以結束）。

### 議程輸出（`export_agenda`）

議程表是在瀏覽器裡畫的（各分會版型、列高平均、html2canvas），網頁的「下載 JPG／PDF」是截那個畫面。伺服器端不另寫一套 renderer，而是**用無頭 Chromium 開同一個 `/agenda` 頁面，請頁面做與按鈕完全相同的截圖**：

1. MCP 工具（Python）檢查權限，產生 R2 的 presigned PUT 網址（PDF 一個、Word 一個、JPG 最多 4 頁，外加一個 `status.json`），再簽一把**20 分鐘的登入 token**（呼叫者本人）。
2. 呼叫 Next 的 `POST /svc/agenda-export`（`app/svc/agenda-export/route.js`，Node runtime）。它驗 token（`JWT_SECRET`）、用 `@sparticuz/chromium` + `puppeteer-core` 以這個身分開 `/agenda?id=…`，等 `window.__agendaExport.ready`，呼叫頁面上的 `jpg()`／`pdf()`／`docx()`（與下載按鈕共用 `captureJPGs`／`capturePDF`／`buildWordBlob`；Word 一樣先用分會上傳的 Word 範本，沒有才用預設範本。分會上傳了該場次的 Word 範本時，PDF／JPG 也和按鈕一樣走 Word 版型（`/api/word-render`），主機沒有 LibreOffice 時退回網頁版型）。
3. 檔案直接 PUT 到 R2，不經過兩邊 function 的回應大小上限。

**非同步**：`export_agenda` 帶 `async: true` 呼叫 route，route 立刻回 202、用 Next 的 `after()` 在回應之後才轉檔，結束時把結果（成功與頁數，或失敗原因）寫進同一個資料夾的 `status.json`。工具馬上回傳工作代碼 `{分會 id}-{資料夾亂數}-{開始時間}`，之後用 `get_agenda_export` 查：沒有 `status.json` 就是還在跑（超過 30 分鐘視為失敗），有就列出資料夾裡的檔案回傳公開連結（路徑含亂數，拿到連結的人都能開）。狀態放在 R2 而不是資料表，Vercel 上一樣能用。改成這樣是因為 1 GB 的 VM 上，有 Word 範本的分會一次要好幾分鐘（LibreOffice 單次轉檔就超過 90 秒），超過 MCP 客戶端等一次呼叫的時間。

注意：
- 只開**自己這個部署**的頁面（不看請求帶來的 host），上傳網址限定本帳號的 R2 網域——請求裡的 token 不會被送去別的地方。正式站從 Python 呼叫時用 `VERCEL_PROJECT_PRODUCTION_URL`，可用 `AGENDA_RENDER_URL` 覆寫。
- Vercel 的 Chromium 沒有中文字型，第一次（每個暖機實例一次）會從 Google Fonts 下載 Noto Sans TC 與 Noto Emoji（黑白，給 ⏱ 這類符號）到 `/tmp/fonts`。**順序很重要**：`@sparticuz/chromium` 只在 `/tmp/fonts` 不存在時才解壓自帶的 `fonts.conf`，所以要先呼叫 `chromium.executablePath()` 再補字型；反過來 Chromium 會沒有字型設定，一導覽就斷線（`Navigating frame was detached`）。
- Vercel 上一次約 10～30 秒（冷啟動較久），`after()` 也受 60 秒的 `maxDuration` 限制。VM 上用網頁版型約 1 分鐘，有 Word 範本會到好幾分鐘（議程頁 PDF、JPG 各轉一次 LibreOffice）。
- 頁面用 `alert()` 報錯，route 會關掉對話框並把文字帶進錯誤訊息。
- 本機開發：Chromium 套件是 Linux 版，設 `CHROME_EXECUTABLE_PATH` 指向本機的 Chrome。不帶 `uploads` 呼叫 route 時檔案以 data URL 直接回傳，不會寫入 R2。

### 從角色試算表帶入（`import_roles`）

`api/index.py` 的 `_parse_roles_sheet` / `_import_sheet_roles` 是 `lib/rolesSheet.js` 與 `app/roles/page.js` 匯入邏輯的 Python 版：同樣的列名對照表、`PM 4-1` 拆成路徑與等級、`TBD` 等視為空白、人名比對會員名單後改成 `Name, LEVEL`、版型沒有的角色略過。**改那兩個 JS 檔的對照表時，Python 這份要一起改。**

### 撤銷授權

- **使用者自己撤銷**：「設定」頁（`/settings`）的「已授權的應用程式」區塊列出目前有效的授權：客戶端名稱、scope（`publish` 標紅）、授權時間、最後使用、到期日。可以逐筆撤銷，也可以全部撤銷。同一個客戶端從兩台裝置授權會是兩筆，可以只撤掉其中一台。
- **客戶端自己登出**：RFC 7009 `POST /api/oauth/revoke`，access token 或 refresh token 都收，撤銷的是整個授權。不論有沒有找到 token 一律回 200。
- **管理員停權**：刪除帳號（FK cascade 一併刪掉授權），或把 status 改回 `pending`（每次呼叫都會檢查），授權都會立即失效。管理員目前不能替別人撤銷個別授權。
- 只能撤銷自己的授權；別人的授權 id 一律回 404。

### 其他注意事項

- 輪換 `MCP_TOKEN_SECRET` 會讓所有 access token 立刻失效（refresh token 不受影響，客戶端會用它換新的 access token）。
- refresh token 輪換的代價：客戶端換 token 時若網路斷掉、沒收到新的 refresh token，下次拿舊的來換會被當成重複使用而撤銷，使用者需要重新連線授權一次。

---

## 權限系統（RBAC）

系統共有三種角色：

| 角色 | 說明 |
|------|------|
| `system_admin` | 最高權限，可 CRUD 所有分會、所有用戶、所有議程 |
| `club_admin` | 可新增 / 編輯**自己分會**的會員（含改他們在本分會的角色、等級，包括自己）、把既有帳號加進本分會、把一般會員移出本分會；可審核 / 拒絕自行註冊的 pending 用戶；可 CRUD 自己分會的議程；可在「分會管理」編輯**自己分會**的設定（品牌、版型、Word 範本、社群帳號），不能新增或刪除分會 |
| `club_member` | 僅能閱覽頁面，無法寫入任何資料 |

`club_admin`／`club_member` 是**每個分會各自的角色**：一個人可以屬於多個分會，在每個分會的角色可以不同（例如在 A 分會是管理員、在 B 分會是一般會員）。`system_admin` 是全站角色，不分分會。

### 多分會會籍

- **資料**：`club_memberships`（`username`, `club_id`, `role`）每列一個「人 × 分會」。教育等級（`users.level`）跟著人，各分會共用。`users.club_id`／`users.role` 保留為**主要分會**與在那裡的角色（登入後一開始所在的分會），由 `api/index.py` 的 `_ensure_membership()`／`_sync_primary()` 與會籍表保持一致——建立、註冊、審核、系統管理員編輯都會呼叫，別處不直接寫 `club_memberships`。
- **一次操作一個分會（「目前分會」）**：每個請求由 `get_current_user()` 依「目前分會」算出 `user["club_id"]` 與在該分會的 `user["role"]`，所以既有的權限檢查不用改、自動套用到目前分會。
  - 網站：側邊欄的「目前分會」切換器（屬於兩個以上分會才會出現）寫入 `active_club` cookie，`/svc` 代理轉成 `X-Active-Club` 標頭。後端只在使用者**確實屬於**該分會時採用，否則退回主要分會——它是偏好，不是授權。
  - MCP：`switch_club` 工具把目前分會記在該授權（`oauth_refresh_tokens.active_club_id`）上；`whoami`、`list_clubs` 會列出所有會籍與目前分會。
  - 指定了自己所屬的另一個分會（例如工具帶 `club_id`），會回「請先切換到該分會」。
  - 議程輸出（`/svc/agenda-export`）以議程所屬分會開啟頁面，不受使用者目前分會影響。
- **會員管理頁**：清單依會籍列出，「角色」欄是在**該分會**的角色，另屬的分會顯示在分會欄下方。
  - 分會管理員：編輯視窗多了「在本分會的角色」；「加入既有會員」用帳號或 Email 把已有帳號的人加進本分會；刪除改為「移出本分會」——對方還屬於其他分會時只移除本分會會籍，只屬於本分會才連帳號一起刪除。
  - 系統管理員：編輯視窗的「所屬分會與角色」可新增／移除會籍並設定各分會角色（`PUT /api/users/{username}/memberships`），「系統管理員」勾選框控制全站角色。

### 特殊規則

- `admin` 帳號由 migration `0002` 初始化，**不可刪除，不可變更角色**
- 自行註冊的用戶預設 `status = 'pending'`，**無法登入**，需由 `club_admin` 或 `system_admin` 審核通過 (`approve`)，或用 `toastmasters.org.tw` 信箱收信驗證後才能登入
- 註冊時「所屬分會」為**選填**（全新部署還沒有分會時也能註冊）：有選分會的申請由該分會的 `club_admin` 審核；沒選的只有 `system_admin` 看得到
- `system_admin` 審核時可同時指定角色與分會（`club_admin` 必須有分會）；`club_admin` 審核一律以 `club_member` 身分加入自己的分會
- 管理員直接建立（`POST /api/users`）的帳號 `must_change_pw = true`，首次登入後系統強制導向改密碼頁面
- `club_admin` 建立用戶或議程時，`club_id` 自動設為其**目前分會**（不可指定其他分會）
- `club_admin` 只能把**目前分會**的 `club_member` 移出（不能移出其他管理員或自己）；要移出管理員，先把他改成一般會員
- `club_admin` 可以改目前分會會員的角色（一般會員 ⇄ 分會管理員，包含自己本人），但不能設為系統管理員，也不能動系統管理員

### 用戶 status 說明

| status | 說明 |
|--------|------|
| `active` | 正常，可登入 |
| `pending` | 自行註冊，等待管理員審核或本人驗證信箱 |

### 前端 UI 規則

`lib/auth.js` 的 `applyRoleUI()` 會依角色隱藏對應元素（`club_member` 另外會把 `.form-scroll-body` 裡的輸入欄位全部 disable）：

| CSS class | 說明 |
|-----------|------|
| `.write-action` | 寫入操作按鈕（`club_member` 看不到） |
| `.system-admin-only` | 系統管理員操作（僅 `system_admin` 看到） |

---

## 正式部署（Vercel）

### 1. Vercel 環境變數設定

至 **Project → Settings → Environment Variables** 新增：

| Key | Value |
|-----|-------|
| `DATABASE_URL` | Neon PostgreSQL **Pooled** 連線字串（見下方說明） |
| `JWT_SECRET` | 隨機產生的密鑰字串 |
| `R2_ACCOUNT_ID` | Cloudflare 帳號 ID |
| `R2_ACCESS_KEY_ID` | R2 API Token Access Key ID |
| `R2_SECRET_ACCESS_KEY` | R2 API Token Secret |
| `R2_BUCKET_NAME` | R2 Bucket 名稱 |
| `R2_PUBLIC_URL` | R2 Public Development URL（`https://pub-xxx.r2.dev`） |
| `CREDENTIALS_SECRET_KEY` | 加密 AI 金鑰與 Meta App Secret 的主密鑰（`openssl rand -base64 32`）。**未設定時儲存金鑰會直接失敗**，不會以明文落地 |
| `MS_CLIENT_ID` / `MS_CLIENT_SECRET` | Microsoft 登入用的 Entra App（見「Microsoft 帳號登入」）。**選填**：沒設就不顯示 Microsoft 按鈕 |
| `MAIL_TENANT_ID`／`MAIL_CLIENT_ID`／`MAIL_CLIENT_SECRET` | 選填，Email 行銷寄信用的 Entra App（見「Email 行銷」）。只設在長駐的站台 |
| `MAIL_SENDER_DOMAIN` | 選填，同上：寄件信箱的網域，例如 `toastmasters.org.tw` |
| `MAIL_SYSTEM_SENDER` | 選填，寄重設密碼信與註冊驗證信的信箱（見「用 Email 重設密碼與驗證註冊」） |
| `SIGNUP_EMAIL_DOMAIN` | 選填，哪個網域的信箱可以自行驗證註冊；預設 `toastmasters.org.tw`，設成空字串就關閉 |
| `MCP_TOKEN_SECRET` | 簽 MCP access token 的密鑰（`python -c "import secrets; print(secrets.token_urlsafe(48))"`）。**必須和 `JWT_SECRET` 不同**；正式站與預覽站建議各用一把。未設定時 MCP 與 OAuth 端點回 503，其他功能不受影響 |
| `DEVICE_BOOTSTRAP_KEY` | 選填，電子名牌的 MQTT 註冊用：和韌體約定的 64 字元固定字串（見「機台管理」） |
| `DEVICE_JWT_PRIVATE_KEY_FILE` | 選填，同上：簽裝置 JWT 的 RSA 私鑰檔（`device-jwt-private.pem`）的路徑 |
| `MQTT_BROKER_HOST`／`MQTT_BROKER_PORT` | 選填，同上：回給名牌的 broker 位址；port 預設 8883 |
| `MQTT_PLATFORM_HOST`／`MQTT_PLATFORM_PORT` | 選填，同上：後端自己連 EMQX 的位址（mTLS，port 預設 8884）。沒設就不連線，註冊、推送內容、亮燈回 503 |
| `MQTT_CA_FILE`／`MQTT_CERT_FILE`／`MQTT_KEY_FILE` | 選填，同上：`ca.crt`、`backend.crt`、`backend.key` 的路徑 |
| `EMQX_API_URL`／`EMQX_API_KEY`／`EMQX_API_SECRET` | 選填，同上：EMQX 5 管理 API 的網址（不含 `/api/v5`）與 API Key，停用、恢復、除役時用 |
| `DEVICE_ONLINE_SECONDS` | 選填，預設 300：這麼久沒收到名牌的 MQTT 訊息就算離線。要比名牌的回報間隔長 |
| `AGENDA_RENDER_URL` | 選填。`export_agenda` 呼叫議程輸出服務的網址（Next 那一側，例如本機 `http://localhost:3000`）。正式站不用設 |
| `CHROME_EXECUTABLE_PATH` | 只有本機開發要設：本機 Chrome 執行檔路徑，給 `/svc/agenda-export` 用 |
| `MCP_PUBLIC_ORIGIN` | 選填。寫死對外網址（例如 `https://agenda.example.com`），MCP 的 resource／issuer 就不再從 `X-Forwarded-Host` 推算。Vercel 上不用設 |

> `JWT_SECRET` 同時被 FastAPI（簽發）與 Next.js `middleware.js`（驗證登入 cookie）讀取，Vercel 上設一次兩邊都拿得到。

### 檔案儲存：R2 與 Azure Blob

Vercel（master）與樹莓派（main）都用 R2（樹莓派用 bucket `clubtools-files`）。程式也支援 Azure Blob（2026-12 以前的 Azure VM 用過）：在 `.env` 設 `AZURE_STORAGE_ACCOUNT`、`AZURE_STORAGE_CONTAINER` 後改用 Blob。後端所有讀寫都經過 `api/index.py` 開頭的 `_store_*`，不直接呼叫 `_r2()`。

- **連線**：`DefaultAzureCredential`：Azure 主機上用 managed identity；其他主機用 service principal 的 `AZURE_TENANT_ID`／`AZURE_CLIENT_ID`／`AZURE_CLIENT_SECRET`。該身分要有容器的「Storage Blob Data Contributor」。使用者指派的身分要再設 `AZURE_CLIENT_ID`。
- **讀取**：Blob 不開公開讀取，檔案由 `GET /api/files/<key>` 轉送，對外網址是 `PUBLIC_BASE_URL/api/files/<key>`（可用 `FILES_PUBLIC_URL` 改）。不需要登入，跟 R2 的公開 bucket 一樣靠路徑裡的亂數讓網址猜不到，所以 MCP 給的下載連結 Claude 抓得到、IG／Threads 發布也抓得到。除了匯出的 `status.json`，每個檔案都只寫一次，回應帶一年的 `immutable` 快取。
- **上傳**：取代 R2 presigned PUT 的是後端自己簽的 `PUT /api/files/upload/<key>?ct=&exp=&sig=`（HMAC、限時、限定 Content-Type）。前端與 `/svc/agenda-export` 的上傳流程不變；議程輸出服務在 VM 上直接打 `FASTAPI_BASE_URL`，不繞回 nginx。
- **舊連結**：Blob 模式下，指向 `R2_PUBLIC_URL` 的連結會對到同一個 key（搬遷保留 key），所以搬遷期間舊連結照常能用。
- **搬遷**：`docker compose exec api python -m api.migrate_storage` 先預覽，再加 `--apply`：把 R2 物件複製到 Blob（已存在且大小相同的跳過，可重跑），再把資料庫所有文字／JSON 欄位裡的 `R2_PUBLIC_URL/` 換成新網址。R2 只讀不刪；確認沒有舊連結再被讀取後，從 `.env` 拿掉 `R2_*` 即可。

以下為**選填**，只有「全站共用一個 App」才需要。各分會自己填 App ID / Secret 時用不到——分會層的值優先，這些只是沒填時的退路：

| Key | Value |
|-----|-------|
| `META_APP_ID` / `META_APP_SECRET` | 全站共用的 Facebook App。**注意變數名是 `META_` 不是 `FACEBOOK_`**，取名 `FACEBOOK_APP_ID` 不會被讀到 |
| `THREADS_APP_ID` / `THREADS_APP_SECRET` | 全站共用的 **Threads** App。跟上面那組是不同的值，見「Threads：獨立的一套」|
| `META_GRAPH_VERSION` | Graph API 版本，預設 `v21.0` |
| `ANTHROPIC_API_KEY` | Claude 文案的伺服器退路（OpenAI 沒有對應退路，一定要使用者自己連）|

> ⚠️ `INVITE_CODE` 已移除：自行註冊改為審核制，不再需要邀請碼。

#### DATABASE_URL：使用 Neon Connection Pooler

為降低 serverless 冷啟動時的 DB 連線延遲，請使用 Neon 的 **Pooled connection string**：

1. Neon Dashboard → 選 Project → **Branches** → 點 branch（`main`）
2. Connection string 區塊將 **Connection type** 切換為 **Pooled connection**
3. 複製連線字串（hostname 中含 `-pooler`），貼入 Vercel `DATABASE_URL`

```
# Pooled 連線字串範例（hostname 含 -pooler）
postgresql://user:pass@ep-xxx-pooler.ap-southeast-1.aws.neon.tech/dbname?sslmode=require
```

> `channel_binding` 參數會由程式碼自動移除，不影響連線。

### 2. 部署

Push 到 GitHub 的 **`master`** 分支，Vercel 自動部署到正式站；其他分支只會產生預覽部署。Vercel 專案的 Framework Preset 要是 **Next.js**；`api/index.py` 會被另外部署成 Python function。

> 正式部署的分支設定在 Vercel 專案 **Settings → Environments → Production → Branch Tracking**，目前是 `master`。改 git 預設分支名稱時這裡要一起改，否則推上去不會部署到正式站。

> **同步到組織 repo（Azure）**：兩個 repo 放的是**同一份程式碼**——本 repo 的 `master` 部署到 Vercel，[toastmasters-d67/agenda-management](https://github.com/toastmasters-d67/agenda-management) 的 `main` 部署到 Azure VM。兩邊的差異只靠環境變數（`NEXT_PUBLIC_BASE_PATH`、`PUBLIC_BASE_URL`、`CHROME_EXECUTABLE_PATH`…）與只有 Docker 會讀的檔案（`Dockerfile.*`、`deploy/`），不再各自改程式碼。
>
> - **只在本 repo 的 `master` 開發。** 更新 `master` 後，手動同步到組織 repo（兩個 repo 沒有 fork 關係，不能直接從這裡的 `master` 開 PR，所以先推一個同步分支）：
>
>   ```
>   git push org master:sync/master --force
>   gh pr create --repo toastmasters-d67/agenda-management --base main --head sync/master --title "同步 master"
>   ```
>
>   `org` 是在本機加的第二個 remote，指向組織 repo（只需設定一次）：`git remote add org https://github.com/toastmasters-d67/agenda-management.git`。之後 `git fetch org` 就能在這裡看到組織的 `main`，`git log org/main..master` 列出還沒同步過去的 commit。
>
>   第一行讓組織 repo 的 `sync/master` 完全等於這裡的 `master`（它只是同步用的分支，`--force` 不影響 `main`）；第二行開「`sync/master` → `main`」的 PR，也可以在組織 repo 網頁上開。上一張同步 PR 還沒合併時只要第一行，那張 PR 會自動帶上新 commit。組織 repo 的 CI 會跑在 PR 上，**合併後才部署到 Azure**。
> - 不要直接在組織 repo 改程式碼；真的改了，請把同樣的修改也提交到這裡的 `master`，否則下次同步的 PR 會把它蓋掉或產生衝突。
> - 組織 repo 的 `.github/workflows/ci-cd.yml` 也在本 repo 裡：它的部署步驟只在 `main` 分支執行，在這裡只會在 PR 上跑建置檢查。

> ⚠️ Vercel **不會自動執行 migration**。每次新增 migration 版本後，請手動在正式 DB 執行 `alembic upgrade head`。

### 3. URL 路由

| URL | 由誰處理 | 設定在 |
|-----|---------|--------|
| `/api/*` | FastAPI（`api/index.py`） | `vercel.json` rewrite |
| `/.well-known/*` | FastAPI（OAuth 探索，免登入） | `vercel.json` rewrite；`middleware.js` 也排除它 |
| `/svc/*` | Next.js route handler → 轉發到 `/api/*` | `app/svc/**` |
| `/index` | `app/agenda/page.js` | `next.config.mjs` rewrite（Next.js 保留 `index` 這個路由名稱） |
| `/` | 轉址到 `/login` | `next.config.mjs` |
| `/login.html`、`/home.html`… | 轉址到不含 `.html` 的新網址；`/admin`、`/admin.html` 轉到 `/member` | `next.config.mjs` |
| 其他頁面 | `app/<route>/page.js`（見「前端頁面」） | — |

未登入（或 cookie 驗不過）造訪頁面時，`middleware.js` 會導向 `/login?next=<原網址>`，登入後回到原頁。回跳目標會解析網址並比對 origin，不接受站外網址。

---

## 正式部署（樹莓派，Docker）

正式站網址：`https://clubtools.toastmasters.org.tw/`。主機是 Raspberry Pi 5（8 GB，Debian 12 arm64），對外只走 Cloudflare Tunnel（主機不開任何 port），管理透過 WireGuard VPN。安裝、設定與日常指令見 [`deploy/pi/README.md`](deploy/pi/README.md)。

（2026-12 以前在 Azure VM `vm-postgen-prod` 上，該 VM 已刪除；舊的部署檔與 nginx 設定見 git 歷史。）

| 元件 | 位置 |
|------|------|
| 前端 Next.js（沒有 basePath） | 容器 `web` |
| FastAPI | 容器 `api` |
| 路由（`/api/*`、`/.well-known/*` → api，其他 → web） | 容器 `proxy`（nginx，`deploy/pi/nginx.conf`），只綁 `127.0.0.1:8080` |
| 對外連線 | 容器 `cloudflared`（Cloudflare Tunnel，Public Hostname 指到 `http://proxy:80`） |
| PostgreSQL 16 | 容器 `db`，資料在外接硬碟 `/mnt/hdd/postgres_data` |
| compose、`.env`、部署腳本 | `/srv/club-management/`（來源 `deploy/pi/`） |
| 檔案 | Cloudflare R2 bucket `clubtools-files` |
| 備份 | `/mnt/hdd/backups/club-management/`，每晚 03:30（台北）一次＋每次更新前一次，保留 14 天 |

### CI/CD（`.github/workflows/ci-cd.yml`）

- **PR / push**：測試、`npm run build`、Python 語法與 import 檢查、從空資料庫跑完全部 migration。
- **push 到 `main`**：api／web 映像在原生 runner 上分別建 arm64 與 amd64，推到 GHCR，貼上 commit SHA 與 `latest`（兩個映像一起換）。
- **部署**：接著由 `deploy` job 連 WireGuard VPN、SSH 進樹莓派跑 `deploy/pi/update.sh`：拉 `latest`，備份 → `alembic upgrade head` → 換容器 → 健康檢查，失敗換回上一版，job 也會顯示失敗。樹莓派不再自己定時檢查。要用到的 secrets 見 [`deploy/pi/README.md`](deploy/pi/README.md)。

### 部署網址要注意的地方

- 程式仍支援子路徑部署（`NEXT_PUBLIC_BASE_PATH`，build 時寫進 bundle）：手寫的 `<a href>`、`<img src>`、`fetch()`、`location.href` 都要透過 `lib/basePath.js` 的 `withBase()`。正式站與 Vercel 都不設。
- 登入 cookie 的 path 跟著 basePath（根目錄就是 `/`）。
- FastAPI 經由 `/svc` 代理收到的 Host 是 `api:8001`，所以 OAuth / MCP 的 issuer 與 resource 以 `PUBLIC_BASE_URL` 為準；Microsoft 登入的回呼網址以 `PUBLIC_ORIGIN` 為準。
- Microsoft 登入（Entra，應用程式 ClubManagementPlatform）的 redirect URI 要登記 `https://clubtools.toastmasters.org.tw/svc/auth/microsoft/callback`；各分會自己的 Meta App 要登記 `https://clubtools.toastmasters.org.tw/club`。
- MCP 端點是 `https://clubtools.toastmasters.org.tw/api/mcp`。MCP 客戶端不跟隨導向，換網址後要改設定、重新授權。
- 舊的 `/club-management/...` 網址由 proxy 以 308 導到根目錄（相對路徑轉址）。
- **MCP 的 `export_agenda`（議程 PDF／JPG）**用無頭 Chromium 開議程頁截圖。`node_modules` 裡內建的 Chromium 是給 Vercel 的 Amazon Linux 版本，在 Alpine 跑不起來，所以 `Dockerfile.web` 另外 `apk add chromium font-noto-cjk font-noto-emoji`（沒有中文字型，議程上的中文會全部變成方框），並把執行檔連到固定的 `/usr/local/bin/agenda-chromium`、設成 `CHROME_EXECUTABLE_PATH`。route 會開 `http://127.0.0.1:3000/agenda`（同一個容器、加上 basePath），不需要額外設定網址。這讓 web 映像大約多 200 MB。
- **正式環境不可以設 `LLM_FAKE`**（設了會用假模型產文案）。

---

## 本地開發

本機要同時跑兩個行程：FastAPI（:8001）與 Next.js（:3000）。瀏覽器開 `http://localhost:3000`，Next.js 的 `/svc/*` 代理會把請求轉到 `http://localhost:8001/api/*`（可用 `FASTAPI_BASE_URL` 覆寫）。

### 第一次設定

```powershell
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
npm install
```

### 之後每次啟動

```powershell
# 終端機 1：後端
.\venv\Scripts\Activate.ps1
uvicorn api.index:app --reload --port 8001

# 終端機 2：前端
npm run dev
```

> 測 MCP 時客戶端要直接連後端看得到的網址（例如 `http://localhost:8001/api/mcp`）。resource URI 是依請求的 host 算的，同一把 token 換個 host 就會被拒絕。

| 文件頁面 | 位址 |
|----------|------|
| Swagger UI | http://localhost:8001/docs |
| ReDoc | http://localhost:8001/redoc |

### 測試

```powershell
# 引擎單元測試：不需要資料庫
python -m pytest -q tests/postgen

# 全部（含 API／MCP）：需要一個「丟了也沒關係」的 PostgreSQL，先跑完 migration
docker run -d --name ea-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=agenda -p 127.0.0.1:55432:5432 postgres:16-alpine
$env:DATABASE_URL = "postgresql://postgres:test@127.0.0.1:55432/agenda"; alembic upgrade head
$env:TEST_DATABASE_URL = $env:DATABASE_URL; python -m pytest -q tests
```

- **`TEST_DATABASE_URL` 絕對不要指向正式資料庫**：測試會建立、刪除分會與使用者。本機 `.env` 的 `DATABASE_URL` 通常就是正式庫，所以測試只看 `TEST_DATABASE_URL`，沒設就跳過 API 測試。
- 測試一律用假模型（`LLM_FAKE=1`），也把 R2 換成假的——本機 `.env` 裡是正式 R2 的憑證。
- CI（`.github/workflows/ci-cd.yml`）起一個 Postgres service，跑完整 migration 再跑 `pytest`。

### 本地 .env 設定

```env
DATABASE_URL=postgresql://...
JWT_SECRET=your-secret
R2_ACCOUNT_ID=your-account-id
R2_ACCESS_KEY_ID=your-access-key
R2_SECRET_ACCESS_KEY=your-secret-key
R2_BUCKET_NAME=your-bucket-name
R2_PUBLIC_URL=https://pub-xxx.r2.dev
CREDENTIALS_SECRET_KEY=用 openssl rand -base64 32 產生
MCP_TOKEN_SECRET=另外產生一把，不要和 JWT_SECRET 相同
# 選填
# MS_CLIENT_ID=...                         # Microsoft 登入；本機的重新導向 URI 也要加進 Entra App
# MS_CLIENT_SECRET=...
# FASTAPI_BASE_URL=http://localhost:8001   # Next.js 代理的後端位址，預設本機 :8001、正式環境同源
# ANTHROPIC_API_KEY=...                    # Claude 文案的伺服器退路
```

Next.js 也會讀 `.env`（`middleware.js` 要用 `JWT_SECRET` 驗 cookie），所以一份 `.env` 兩邊共用。

> `CREDENTIALS_SECRET_KEY` 本機與 Vercel **必須是同一組**，否則兩邊存的金鑰互相解不開。輪換它會讓既有金鑰全部失效，需要各使用者重新設定一次。

---

## Database Migration（Alembic）

Schema 版本管理使用 **Alembic**。

### 部署新環境 / 第一次初始化

```powershell
.\venv\Scripts\Activate.ps1
alembic upgrade head
```

這個指令會依序執行所有 migration：

1. `0001` — 建立 `users`、`agendas`、`members` 資料表
2. `0002` — 新增預設 `admin` 帳號（密碼見部署文件）
3. `0003` — 建立 `clubs` 資料表；`members` 加 `club_id` 外鍵
4. `0004` — `users` 加 `role`、`club_id`；`agendas` 加 `club_id`；`admin` 升為 `system_admin`
5. `0005` — `users` 加 `level`；廢棄並刪除 `members` 資料表
6. `0006` — `users` 加 `must_change_pw`（admin 建立帳號首次登入強制改密碼）
7. `0007` — `users` 加 `status`（`active` / `pending` 審核制）
8. `0008` — `clubs` 加品牌欄位 + `template_key` + `settings`（分會專屬品牌與版型）
9. `0009` — 建立 `social_posts`（社群貼文草稿，`variants` / `images` 為 JSONB）
10. `0010` — 建立 `user_ai_credentials`（個人 AI 金鑰，加密存）
11. `0011` — 建立 `ai_jobs`（生圖／發布工作，前端輪詢）
12. `0012` — 建立 `club_secrets`（分會層級密鑰：Meta App Secret、分會共用 AI 金鑰）、`club_social_accounts`（已連接的粉專／IG／Threads）；`social_posts` 加 `published`
13. `0013` — 建立 Pathways 目錄四張表並匯入初始資料
14. `0014` — `social_posts` 加 `kind`（`promo` / `recap` / `other`，既有資料設為 `other`）
15. `0015` — 建立 `oauth_codes`、`oauth_refresh_tokens`（MCP 的 OAuth 授權）
16. `0016` — 兩張 OAuth 表加 `client_name`（同意當下記下客戶端名稱，給「已授權的應用程式」顯示）
17. `0017` — `users` 加 `email`（不分大小寫唯一）與 `ms_sub`（綁定的 Microsoft 身分，唯一）
18. `0018` — `oauth_refresh_tokens` 加 `grant_id`（授權的固定識別碼，回填為原 `token_hash`，已發出的 access token 不受影響）與 `prev_token_hash`（refresh token 輪換與重複使用偵測）
19. `0019` — 建立 `club_memberships`（多分會會籍，每列一個人 × 分會與在該分會的角色），以現有的 `users.club_id`／`users.role` 回填；`oauth_refresh_tokens` 加 `active_club_id`（MCP `switch_club`）
20. `0020` — 建立 `machines`、`machine_pairings`、`machine_tokens`（電子名牌，見「機台管理」；`0031` 加上 MQTT 裝置註冊，`0032` 改成 JWT 登入並加上顯示內容推送、活動與抽人亮燈）
21. `0021` — `clubs.template_key` 預設值改為 `compact`
22. `0022` — 版型 `compact` 改名為 `standard`（既有分會一併更新），預設值改為 `standard`

### 常用指令

| 指令 | 說明 |
|------|------|
| `alembic history` | 查看所有 migration 版本 |
| `alembic current` | 查看 DB 目前在哪個版本 |
| `alembic upgrade head` | 執行全部尚未套用的 migration |
| `alembic downgrade -1` | 回滾上一個版本 |
| `alembic revision -m "描述"` | 建立新 migration 檔 |

### 新增欄位的流程

```powershell
# 1. 建立新 migration
alembic revision -m "add_avatar_to_users"

# 2. 編輯產生的檔案，填入 upgrade / downgrade
#    migrations/versions/xxxx_add_avatar_to_users.py

# 3. 套用
alembic upgrade head
```

### 測試 Migration（上正式 DB 前）

建議先用獨立的測試 DB 驗證，確認無誤再套用正式環境。

**1. 在 Neon 建立新的測試 Project**
> [console.neon.tech](https://console.neon.tech) → New Project → 取得 Pooled connection string

**2. 暫時替換 `.env` 的 `DATABASE_URL`**
```env
DATABASE_URL=postgresql://user:pass@ep-xxx-pooler.../neondb?sslmode=require
```

**3. 跑 migration 並驗證**
```powershell
.\venv\Scripts\alembic.exe upgrade head
.\venv\Scripts\alembic.exe current   # 應顯示 0017 (head)
```

**4. 確認無誤後，將 `.env` 改回正式 DB，再執行一次**
```powershell
.\venv\Scripts\alembic.exe upgrade head
```

> **Rollback**：若需要回滾，`alembic downgrade -1` 回一版，`alembic downgrade base` 全部清除。
> 正式 DB 執行 downgrade 前請務必備份，`DROP TABLE` 無法復原。

---

## Cloudflare R2 設定

主題圖片透過 R2 儲存，需完成以下設定：

1. 建立 R2 Bucket，開啟 **Public Development URL**
2. 建立 R2 API Token（權限：**Object Read & Write**）
3. 在 Bucket **Settings → CORS Policy** 加入：

```json
[
  {
    "AllowedOrigins": ["*"],
    "AllowedMethods": ["PUT"],
    "AllowedHeaders": ["*"],
    "MaxAgeSeconds": 3600
  }
]
```

圖片命名規則（presign 依 `club_id` 分資料夾）：

- 帶 `club_id`：`media/clubs/{club_id}/...`
  - 議程主題圖：`media/clubs/3/2026-05-20_No280_213022.jpg`
  - 分會 logo/QR/第二頁圖：`media/clubs/3/{時間}_{uuid}.png`
- 未帶 `club_id`：fallback 到扁平 `media/{時間}_{uuid}.png`

> **分會圖片採「延後上傳」**：在 `/club` 選圖時只在瀏覽器本地預覽快取，按「儲存」才上傳 R2。
> - 新增分會：先 `POST` 建立分會拿到 id → 把快取的圖上傳到 `media/clubs/{新id}/` → `PUT` 寫回 URL。
> - 編輯既有分會：直接上傳到該分會資料夾後存檔。
> - 按「取消」不會上傳，不留孤兒檔。
>
> 議程主題圖（`/index`）仍為選檔即時上傳，帶該議程所屬分會（system_admin 用所選分會、其餘用自己分會）。

---

## 前端頁面

| 頁面（Vercel URL） | 檔案 | 說明 | 最低權限 |
|--------------------|------|------|----------|
| `/login` | `app/login/page.js` | 登入 / 自行註冊（送出後需等待審核）/ Microsoft 登入與申請；支援 `?next=` 回跳 | 無 |
| `/reset-password` | `app/reset-password/page.js` | 信中連結的目的地：重設密碼、確認註冊並設定密碼 | 信中的 token |
| `/home` | `app/home/page.js` | 會務管理 Dashboard，含統計卡片、議程列表 | 任何登入用戶 |
| `/index` | `app/agenda/page.js` | 議程表產生器，即時預覽並可匯出 PDF / JPG | 任何登入用戶 |
| `/roles` | `app/roles/page.js` | 角色安排，多場例會 × 角色矩陣，人選可下拉選取或自由輸入 | `club_admin`（寫入） |
| `/social` | `app/social/page.js` | 社群發文，AI 產生文案／生圖、海報版型、各平台版本與規則檢查、發布；個人與分會共用 AI 金鑰也在這裡設定 | `club_admin`（寫入） |
| `/email` | `app/email/page.js` | Email 行銷：區塊編輯器與預覽、來賓名單、寄送與排程、寄送結果與點擊、寄件設定 | `club_admin` |
| `/member` | `app/member/page.js` | 會員管理，新增、編輯（含 Email）、批量匯入、審核、重設密碼、移除會員；system_admin 另可設定角色與所屬分會 | `club_admin`（寫入） |
| `/club` | `app/club/page.js` | 分會管理：新增／刪除分會、品牌、版型設定、社群帳號（Meta App）設定 | `system_admin`；`club_admin` 只看到並編輯自己的分會，不能新增／刪除 |
| `/machines` | `app/machines/page.js` | 機台管理：輸入名牌上的配對碼綁定會員、換綁、解除綁定、停用／恢復／除役（需選原因）、刪除；系統管理員可指定機台所屬分會；顯示型號、韌體與最後上線時間 | `club_admin` |
| `/badge` | `app/badge/page.js` | 我的名牌：修改自己 MQTT 名牌顯示的姓名、職稱、單位、身分、Logo，並看名牌是否已更新 | 任何登入用戶 |
| `/activities` | `app/activities/page.js` | 活動抽人：活動、（多層）組別、參加者、報到，隨機抽一位讓他的名牌亮燈 | `club_admin` |
| `/pathways` | `app/pathways/page.js` | Pathways 路徑管理：路徑、各級必修、專案中英名稱、選修清單 | `system_admin` |
| `/change-password` | `app/change-password/page.js` | 修改密碼；admin 建立帳號後首次登入強制跳轉；沒有密碼的帳號在這裡設定第一組（不需舊密碼） | 任何登入用戶 |
| `/mcp` | `app/mcp/page.js` | 「AI 助理串接」：Claude／ChatGPT／Codex 串接步驟、授權選項說明、全部 MCP 功能與所需授權和角色（依登入者角色標出可用的項目）。網址、scope、工具清單都由 `GET /api/mcp/catalog` 提供 | 任何登入用戶 |
| `/oauth/authorize` | `app/oauth/authorize/page.js` | MCP 客戶端的授權同意畫面，scope 逐項勾選 | 任何登入用戶 |
| `/settings` | `app/settings/page.js` | 設定：修改自己的中英文姓名；查看帳號、Email、分會、角色；設定／變更密碼；連結／解除 Microsoft 帳號；列出並撤銷已授權的應用程式 | 任何登入用戶 |

前端不直接打 `/api/*`：一律透過 `lib/api.js` 打同源的 `/svc/*`，由 Next.js 在伺服器端附上 Bearer token。JWT 只存在 httpOnly cookie 裡，前端 JS 讀不到。

---

## API 端點

### 認證

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| POST | `/api/auth/register` | 自行註冊；帳號預設 `status=pending`，**需審核後才能登入**；`club_id` 選填 | 無 |
| GET  | `/api/auth/email/config` | 能否用 Email 重設密碼、哪個網域可驗證註冊（`{reset, signupDomain}`） | 無 |
| POST | `/api/auth/register/email` | 用指定網域的信箱註冊，寄出驗證信；再送一次會重寄 | 無 |
| POST | `/api/auth/forgot-password` | `{account}`（帳號或 Email），寄重設密碼信；回應不透露帳號是否存在 | 無 |
| POST | `/api/auth/email-link`、`/api/auth/email-link/complete` | 查詢信中連結的用途；設定新密碼（註冊的同時啟用帳號） | 信中的 token |
| POST | `/api/auth/login` | 登入，回傳 JWT token（有效期 24 小時）；`pending` 帳號拒絕登入 | 無 |
| GET  | `/api/auth/verify` | 驗證 token，回傳 username / role / club_id / must_change_pw / has_password | 已登入 |
| PUT  | `/api/auth/change-password` | 修改自己的密碼；成功後清除 `must_change_pw` 旗標。帳號沒有密碼時不需 `old_password` | 已登入 |
| GET  | `/api/auth/microsoft/config` | 是否啟用 Microsoft 登入（`{enabled}`） | 無 |
| GET  | `/api/auth/microsoft/authorize-url` | 組 Microsoft 授權網址（由 `/svc/auth/microsoft/start` 呼叫） | 無 |
| POST | `/api/auth/microsoft/callback` | 換 code、驗 id_token、對應帳號；回傳 `login` / `pending` / `signup` / `linked`（由 `/svc/auth/microsoft/callback` 呼叫；`mode=link` 需帶登入 token） | 無／已登入 |
| POST | `/api/auth/microsoft/register` | 用 sign-up ticket（30 分鐘）建立 `pending` 帳號 | 無（持有 ticket） |

### 我的帳號

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| GET    | `/api/me` | 自己的個人資料、各分會會籍、是否有密碼、是否連結 Microsoft、`canEditEmail` | 已登入 |
| PUT    | `/api/me` | 修改自己的中英文姓名、等級；`roles` 只能把自己在某分會從 club_admin 降為 club_member（不能自己升級）；`email` 只有 system_admin 或在任一分會是 club_admin 的人能改 | 已登入 |
| DELETE | `/api/me/microsoft` | 解除 Microsoft 連結（沒有密碼時拒絕） | 已登入 |

### 議程管理（需 Bearer Token）

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| GET    | `/api/agendas` | 取得議程列表（支援 `date`、`date_from`、`date_to`、`page`、`limit`、`club_id`、`full`、`order`） | 已登入 |
| POST   | `/api/agendas` | 新增議程 | `club_admin` 以上 |
| GET    | `/api/agendas/{id}` | 取得單一議程 | 已登入 |
| PUT    | `/api/agendas/{id}` | 更新議程 | `club_admin` 以上 |
| DELETE | `/api/agendas/{id}` | 刪除議程 | `club_admin` 以上 |

> `club_admin` 只能看到 / 操作自己分會的議程；`system_admin` 可看到全部。

`GET /api/agendas` 的選用參數：

| 參數 | 說明 |
|------|------|
| `full=1` | 每筆額外回傳完整的 `data` JSONB，避免一場一次 GET 的 N+1 請求（角色安排頁一次取多場用） |
| `order=date` | 改以 `meeting_date DESC NULLS LAST` 排序（預設為 `updated_at DESC`） |
| `order=date_asc` | 同上，但由舊到新（`meeting_date ASC NULLS LAST`）——CHINA 議程頁靠 `date_from` + `limit=1` 查「日期最近的下一場」時用 |
| `date_from` / `date_to` | `meeting_date` 範圍（起訖皆含），可只給單邊。給任一邊時，沒有 `meeting_date` 的議程會被排除 |

> `total` 回傳的是**篩選後**的總數，因此可用來判斷是否被 `limit` 截斷。

> 列表每筆另含 `clubId`。未帶這兩個參數時回傳格式與行為不變。

### 分會管理（需 Bearer Token）

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| GET    | `/api/clubs` | 取得分會列表（含品牌與 `template_key` 等欄位；**不需登入**，註冊表單只取 `id/name`） | 無 |
| POST   | `/api/clubs` | 新增分會（可帶品牌欄位 + `template_key`） | `system_admin` |
| PUT    | `/api/clubs/{id}` | 更新分會名稱與品牌 / 版型 | `club_admin` 以上（只能改自己的分會） |
| PUT    | `/api/clubs/{id}/agenda-templates` | 儲存分會的所有議程版型（預設＋其他），含 Word 範本 | `club_admin` 以上（只能改自己的分會） |
| DELETE | `/api/clubs/{id}` | 刪除分會 | `system_admin` |
| GET    | `/api/pathways` | Pathways 目錄（路徑、各級必修、專案、選修清單） | 已登入 |
| PUT    | `/api/pathways` | 整份取代 Pathways 目錄；專案改名時同步更新既有議程 | `system_admin` |
| GET    | `/api/social-posts` | 貼文草稿列表（依分會） | 已登入 |
| POST   | `/api/social-posts` | 新增貼文草稿 | `club_admin` |
| GET/PUT/DELETE | `/api/social-posts/{id}` | 讀取／更新／刪除單則貼文 | 讀已登入，寫 `club_admin` |
| POST   | `/api/social-posts/generate` | 用呼叫者選定的 AI 帳號（Claude／ChatGPT）產生各平台文案 | `club_admin` |
| POST   | `/api/ai-jobs` | 建立生圖／發布工作，立刻回傳 job id | `club_admin` |
| POST   | `/api/ai-jobs/{id}/run` | 認領並執行該工作（前端不等它回應） | `club_admin` |
| GET    | `/api/ai-jobs/{id}` | 輪詢工作狀態與結果 | 已登入（限自己的工作） |
| GET    | `/api/clubs/{id}/social-config` | Meta App 設定與各平台連接狀態（**不含 secret／token**） | `club_admin` |
| PUT    | `/api/clubs/{id}/social-config` | 設定 Meta App ID／Secret（secret 加密存） | `club_admin` |
| GET    | `/api/clubs/{id}/meta/oauth-url` | 取得 Meta 授權跳轉網址 | `club_admin` |
| POST   | `/api/clubs/{id}/meta/connect` | 用 code 換長效 token，回傳可選的粉專清單 | `club_admin` |
| POST   | `/api/clubs/{id}/meta/select-page` | 確定要連接的粉專（含其 IG 帳號） | `club_admin` |
| DELETE | `/api/clubs/{id}/social-accounts/{platform}` | 中斷某平台的連接 | `club_admin` |
| GET    | `/api/meeting-fields` | 一場例會的日期／時間／地址／入場費（版型與文案共用） | 已登入 |
| GET    | `/api/ai-models` | 可選的文案／生圖模型清單與預設值 | 已登入 |
| GET    | `/api/clubs/{id}/ai-credentials` | 分會共用 AI 帳號的連接狀態（**不回金鑰**） | `club_admin` |
| PUT/DELETE | `/api/clubs/{id}/ai-credentials/{provider}` | 設定／移除分會共用 AI 金鑰 | `club_admin` |
| GET    | `/api/me/ai-credentials` | 自己已連接哪些 AI 服務（**只回末四碼，不回金鑰**） | 已登入 |
| PUT    | `/api/me/ai-credentials/{provider}` | 設定自己的 API 金鑰（加密後存） | 已登入 |
| DELETE | `/api/me/ai-credentials/{provider}` | 移除自己的金鑰 | 已登入 |
| GET    | `/api/clubs/{id}/roles-sheet` | 後端代抓該分會 `settings.roles_sheet_url` 綁定的 Google Sheet，回傳 CSV 原文（角色安排頁匯入用） | `club_admin`（限自己分會） |

> `/api/clubs` 回傳每個分會的 `name_zh / name_en / charter_no / founded_date / fee / logo_url / fb_qr_url / line_qr_url / template_key / settings`。Logo/QR 透過既有的 `/api/upload/presign` 上傳至 R2 後，URL 存進對應欄位。

### 用戶 / 會員管理（需 Bearer Token）

> **注意：** `members` 資料表已廢棄，會員資料統一由 `users` 管理。

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| GET    | `/api/users` | 取得用戶列表（含 level、status、email、microsoftLinked；`?club_id=X` 可篩選） | 已登入 |
| POST   | `/api/users` | 新增單一用戶（直接 `active`，`must_change_pw=true`） | `club_admin` 以上 |
| POST   | `/api/users/bulk` | 批量建立 `club_member`（username 自動從 name_en 產生） | `club_admin` 以上 |
| PUT    | `/api/users/{username}` | 更新用戶資料（club_admin：name / level / email；system_admin：另含 role / club_id）。`email` 省略不變、`""` 清空，重複回 400 | `club_admin` 以上 |
| PUT    | `/api/users/{username}/reset-password` | 管理員替用戶重設密碼（至少 6 字元；club_admin 限同分會） | `club_admin` 以上 |
| PUT    | `/api/users/{username}/approve` | 審核通過 pending 用戶（設 status = 'active'）；`system_admin` 可帶 `{role, club_id}` 同時分派角色與分會 | `club_admin` 以上 |
| DELETE | `/api/users/{username}/reject` | 拒絕並刪除 pending 用戶 | `club_admin` 以上 |
| DELETE | `/api/users/{username}` | system_admin：刪除帳號（`admin` 不可刪）。club_admin：把目前分會的 club_member 移出本分會，對方不屬於其他分會時才連帳號刪除（回傳 `removed: membership／account`） | `club_admin` 以上 |
| POST   | `/api/clubs/{club_id}/members` | 把既有帳號（`who`：帳號或 Email）加進分會，`role` 為 `club_member`／`club_admin`。club_admin 只能加進目前分會 | `club_admin` 以上 |
| PUT    | `/api/users/{username}/memberships` | 一次設定一個人的所有會籍與各分會角色 | `system_admin` |

#### 批量建立（`/api/users/bulk`）

```json
{
  "members": [
    { "name_zh": "王小明", "name_en": "Wang Xiaoming", "level": "TM" }
  ],
  "club_id": 1,
  "default_password": "Toastmasters1"
}
```

- `username` 自動從 `name_en` 小寫去除特殊字元產生，重複時加流水號
- 所有帳號建立後 `must_change_pw = true`

### 圖片上傳（需 Bearer Token）

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| POST | `/api/upload/presign` | 取得 R2 Presigned URL（前端直傳）；帶 `club_id` 時，分會管理員只能傳到自己的分會 | `club_admin` 以上 |
| GET  | `/api/image-proxy` | 代理取得 R2 私有圖片（`?url=...`） | 已登入 |

### 機台管理（電子名牌）

名牌有兩種，都在 `/machines` 頁管理、都存在 `machines` 表：**MQTT 裝置**（`/api/devices/*`，照裝置平台的協定）與**配對碼名牌**（`/api/machines/*`）。

#### MQTT 裝置（`/api/devices/*`）

照 2027-01 和機台方定案的協定（Name Badge Platform Integration API、MQTT Protocol for EMQX）。名牌用 HTTPS 註冊、登入換 JWT，其餘都走 MQTT。

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| POST | `/api/devices/register` | `{deviceSn, productId, hardwareRevision, firmwareVersion, bootstrapSecret, components}` → 202 `{deviceId, deviceSn, status, operationId, registrationStatus, mqtt: {brokerHost, brokerPort, jwt, expiresAt}}` | bootstrap secret |
| POST | `/api/devices/login` | `{deviceSn, bootstrapSecret}` → `{accessToken, tokenType, expiresAt, mqtt: {…}}`，兩把 JWT 都是 24 小時 | bootstrap secret |
| POST | `/api/devices/verify` | 給 Log Server 用 → `{valid, deviceId, deviceSn, productId, status, scope, expiresAt}`。Token 無效或過期回 401、裝置停用或除役回 403，兩者的 `valid` 都是 `false` | `accessToken` |
| POST | `/api/devices/{deviceId}/suspend`、`/reactivate`、`/retire` | `{reason, description?}` → `{deviceId, deviceSn, status, suspendedAt／reactivatedAt／retiredAt, reason}`，除役另有 `credentialsRevoked` | `club_admin` 以上（本分會） |
| POST | `/api/devices/{deviceId}/profile/resend` | 把目前內容再送一次（同版次、新 operationId） | 同上 |
| GET  | `/api/badge/me` | 自己名牌的內容與狀態；沒有名牌時 `{"badge": null}` | 已登入 |
| PUT  | `/api/badge/me` | `{revision?, profile: {name, jobTitle?, organization?, organizationUnit?, role?, logoUrl?}}`，整份取代 → 202 `{operationId, deviceId, revision, status}`；版次過時回 409 | 已登入 |
| POST | `/api/command` | `{requestId, activityId, groupId?, commandType: "HIGHLIGHT_BADGE", parameters: {durationMs, intervalMs}}` → 202 `{commandId, participantId, deviceId, status}` | `club_admin` 以上（該活動的分會；跨分會活動限 `system_admin`） |

時間都是 Unix 秒。MQTT 送不出去時回 `{"error": {"code": …}, "detail": …}`：409 `MQTT_NO_SUBSCRIBERS`、502 `MQTT_REJECTED`、503 `MQTT_UNAVAILABLE`、504 `MQTT_PUBACK_TIMEOUT`。

- `bootstrapSecret` = `HMAC-SHA256(key=DEVICE_BOOTSTRAP_KEY, message=deviceSn)` 的十六進位字串；金鑰直接用那 64 個字元（當文字，不解碼成 32 bytes）。
- JWT 用 RS256 簽（`DEVICE_JWT_PRIVATE_KEY_FILE`）：`aud` 是 `emqx` 的給 MQTT，`log-server` 的給 Log Server，互相不能用，也不能當會員登入。
- **先存再送**：要送的先存成 `PENDING`，broker 收下（PUBACK）才變 `MESSAGE_SENT`，名牌確認才是 `REGISTERED`／`APPLIED`。120 秒沒確認記為 `FAILED`／`ACK_TIMEOUT`；之後才到的確認仍然算數。
- **`0x10`（沒有人訂閱）只有亮燈指令算失敗**。`config/set` 是 retained，broker 已經存下來，名牌連上就會收到；第一次註冊的名牌本來就還沒訂閱，照文件的嚴格規則會永遠註冊不了。這點和文件不同，改在 `_publish()` 一處。
- `config/set` 每台只保留一則，所以註冊還沒結束時，顯示內容先等著（`PENDING`），結束後自動送出。
- 綁定會員就會推送預設內容（姓名、分會、等級、分會 Logo），會員可在「我的名牌」改。換人會換新的 `assignmentId`，版次繼續往上加。
- 解除綁定、換分會、除役、會員退出分會：清掉 broker 上保留的內容。**協定沒有「清空畫面」的訊息**，名牌螢幕會停在原本的內容，直到綁給下一位。
- broker 連不上時，綁定照樣存檔，恢復後自動補送。
- 停用與除役是在 EMQX 封鎖該帳號（username = deviceSn）並踢下線，因為 JWT 在 24 小時內都有效。EMQX 管理 API 沒設定回 503、沒回應回 502，資料庫都不變更。除役後同一序號不能再註冊。
- 一位會員有多台名牌時，「我的名牌」和抽人都以最後綁定的那台為準。
- 抽人的條件：已報到、名牌完成註冊、使用中、在線、已確認顯示本人目前的內容。指定組別時包含子組別，沒有人符合就回 409，不會擴大範圍。同一個 `requestId` 重送會得到同一位；30 秒內沒開始就作廢。
- 新註冊的裝置沒有分會：系統管理員在 `/machines` 指定分會，之後該分會的管理員就能綁定會員。
- 後端只能有**一個 API 行程**連 broker（固定的 client id、行程內的鎖），`uvicorn --workers 1` 不要改。Vercel 沒有常駐行程，不設這些變數。

**EMQX 要有的設定**

| 項目 | 設定 |
|------|------|
| 名牌用的 listener（8883，對外） | TLS（`emqx.crt`／`emqx.key`），關閉其他匿名登入。JWT 驗證：從 `password` 取、RS256、公鑰 `device-jwt-public.pem`，檢查 `iss = name-badge-backend`、`aud = emqx`、`sub = ${username}`、`deviceId = ${clientid}`，`disconnect_after_expire = true` |
| 後端用的 listener（8884，不對外） | mTLS：`verify = verify_peer`、`fail_if_no_peer_cert = true`、`cacertfile = ca.crt`，只允許 `backend.crt`；這個 listener 不套 JWT 驗證 |
| 名牌的權限（`no_match = deny`） | 可訂閱 `v1/products/name-badge/devices/${username}/config/set`、`…/commands/request`；可發佈 `…/config/ack`、`…/commands/result`、`device/${username}/report` |
| 後端的權限 | 發佈 `v1/products/name-badge/devices/+/config/set`（要能 retain）、`…/commands/request`；訂閱 `…/+/config/ack`、`…/+/commands/result`、`device/+/report` |
| 憑證 | EC 金鑰要用具名曲線（`prime256v1`），OpenSSL 3 不接受寫明曲線參數的憑證。`emqx.crt` 的 SAN 要同時有對外主機名與 `MQTT_PLATFORM_HOST` |

活動 API（都要 `club_admin` 以上、限自己分會。沒有分會的活動是**跨分會活動**，例如年會：各分會的會員都能加入，只有 `system_admin` 能建立和管理；`activityId` 是 `ACT-…`、`groupId` 是 `G-…`、`participantId` 是 `P-…`）：

| 方法 | 路徑 | 說明 |
|------|------|------|
| GET／POST | `/api/activities` | 列表；新增 `{name, club_id?}`（`system_admin` 不帶 `club_id` 就是跨分會活動） |
| GET／PUT／DELETE | `/api/activities/{id}` | 內容（組別、參加者與能不能抽、最近 20 次抽選）；改 `{name?, status?}`；刪除 |
| POST | `/api/activities/{id}/groups` | `{name, parentId?}`；`PUT`／`DELETE …/groups/{gid}` 改名、刪除（子組一起刪，組員留在活動） |
| POST／PUT | `/api/activities/{id}/participants` | 加入 `{usernames, groupId?}`（限本分會會員；跨分會活動是任何分會的會員）；報到或換組 `{participantIds, checkedIn?, groupId?}` |
| DELETE | `/api/activities/{id}/participants/{pid}` | 移出活動 |

#### 配對碼名牌（`/api/machines/*`）

名牌本身沒有帳號，用自己的機台憑證（`mt_…`）；這把憑證**只能**打下面「名牌」三支，不能當會員登入用。管理端則是一般的登入 JWT。

**名牌韌體流程**

1. `POST /api/machines/register` `{"serial": "<序號>"}` → `{machine_id, pairing_code, poll_secret, expires_in: 600, poll_interval: 5}`。螢幕顯示 `pairing_code`。同一序號重新註冊會沿用同一台機台，只換新的配對碼。
2. 每 `poll_interval` 秒 `POST /api/machines/token` `{machine_id, poll_secret}`：
   - `{"status": "pending"}` → 繼續等
   - `{"status": "paired", "access_token": "mt_…"}` → 存起來（只會給一次）
   - 404 → 配對碼過期或被新的取代，回到第 1 步
3. 約每 60 秒 `GET /api/machines/me/badge`，帶 `Authorization: Bearer mt_…`，以及上次拿到的 `If-None-Match`：
   - 200 → `{machineName, member: {nameZh, nameEn, level}, club: {name, nameZh, nameEn, logoUrl}}`，回應標頭有 `ETag`
   - 304 → 內容沒變
   - 403 → 被停用，顯示「已停用」並繼續輪詢（重新啟用後就會恢復，不用重新配對）
   - 401 → 被解除綁定、刪除，或綁定的會員已不在這個分會，回到第 1 步

`logoUrl` 可能是完整網址，也可能是站內路徑（如 `/media/...`），名牌要自行補上網站來源。

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| POST | `/api/machines/register` | 名牌註冊，取得配對碼 | 無（名牌） |
| POST | `/api/machines/token` | 名牌輪詢取得憑證 | `poll_secret`（名牌） |
| GET  | `/api/machines/me/badge` | 名牌要顯示的內容（ETag） | 機台憑證 |
| GET  | `/api/machines` | 機台列表；system_admin 可帶 `?club_id=`，不帶則列出全部分會 | `club_admin` 以上 |
| POST | `/api/machines/pair` | `{code, username, name?, club_id?}` 用配對碼綁定本分會會員；system_admin 必須帶 `club_id` | `club_admin` 以上 |
| PUT  | `/api/machines/{id}` | `{name?, username?, unbind?, status?}` 改名、換綁（不需重新配對）、解除綁定（撤銷憑證）、啟用／停用；system_admin 可用 `club_id` 指定所屬分會（會解除原綁定） | `club_admin` 以上（本分會） |
| DELETE | `/api/machines/{id}` | 刪除機台；MQTT 裝置不能刪除，要用除役 | `club_admin` 以上（本分會） |

規則：

- 只能綁定**機台所屬分會**的會員；會員之後退出該分會，名牌就收到 401，列表上標示「已不是本分會會員」。
- 名牌若已綁定在別的分會，club_admin 不能用配對碼直接搶走，要由原分會先解除綁定。system_admin 不受這個限制。
- 註冊後超過一天都沒有配對到任何分會的機台，會在下次有名牌註冊時清掉。

### OAuth 與 MCP

這組端點給 MCP 客戶端用，認證方式跟上面不同：MCP 端點吃的是 OAuth access token，不是登入 JWT。細節見「MCP：讓 AI 助理操作這個系統」。

| 方法 | 路徑 | 說明 | 權限 |
|------|------|------|------|
| GET  | `/.well-known/oauth-protected-resource`（及 `/api/mcp` 後綴版） | RFC 9728 資源中繼資料 | 無 |
| GET  | `/.well-known/oauth-authorization-server` | RFC 8414 授權伺服器中繼資料 | 無 |
| GET  | `/api/oauth/authorize-info` | 同意畫面要顯示的客戶端名稱與 scope（會先驗證請求） | 已登入 |
| POST | `/api/oauth/authorize` | 使用者按「允許」，發授權碼並回傳要跳轉的網址 | 已登入 |
| POST | `/api/oauth/token` | 授權碼／refresh token 換 access token（form-encoded） | 無（靠 PKCE 與授權碼） |
| POST | `/api/oauth/register` | RFC 7591 動態註冊客戶端（JSON），回傳 `dcr:` 開頭的 client_id | 無 |
| POST | `/api/oauth/revoke` | RFC 7009 撤銷（form-encoded，`token` 可以是 access 或 refresh token；帶 `client_id` 時只能撤自己的）；一律回 200 | 無（持有 token 即可） |
| GET  | `/api/me/oauth-grants` | 自己目前有效的授權列表 | 已登入 |
| DELETE | `/api/me/oauth-grants/{id}` | 撤銷自己的一筆授權 | 已登入 |
| DELETE | `/api/me/oauth-grants` | 撤銷自己的全部授權 | 已登入 |
| GET  | `/api/mcp/catalog` | 給 `/mcp` 說明頁：伺服器網址、scope、依分組的工具清單（白話說明 `_TOOL_SUMMARY`、最低角色 `_TOOL_MIN_ROLE`） | 登入 JWT |
| POST | `/api/mcp` | MCP JSON-RPC：`tools/list`、`tools/call` | MCP access token |
| GET / DELETE | `/api/mcp` | 一律 405 | — |

---

## 資料庫 Schema

```sql
CREATE TABLE clubs (
    id           SERIAL PRIMARY KEY,
    name         VARCHAR(100) NOT NULL UNIQUE,   -- 選單顯示用名稱
    name_zh      VARCHAR(150),                   -- 議程表頭中文全名
    name_en      VARCHAR(150),                   -- 議程表頭英文名
    charter_no   VARCHAR(50),                    -- 章程編號
    founded_date VARCHAR(20),                    -- 成立日（字串）
    fee          VARCHAR(50),                    -- 會費字串
    logo_url     TEXT,                           -- R2 Logo URL
    fb_qr_url    TEXT,                           -- R2 Facebook QR URL
    line_qr_url  TEXT,                           -- R2 LINE QR URL
    template_key VARCHAR(50) NOT NULL DEFAULT 'standard',  -- 議程版型代號
    settings     JSONB DEFAULT '{}'::jsonb,      -- 版型專屬設定（slogan/venue/scheduleZh…，依版型 manifest）
    created_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE users (
    id             SERIAL PRIMARY KEY,
    username       VARCHAR(50) UNIQUE NOT NULL,
    password_hash  TEXT NOT NULL,
    name_en        VARCHAR(100),
    name_zh        VARCHAR(100),
    role           VARCHAR(20)  NOT NULL DEFAULT 'club_member',
    club_id        INTEGER REFERENCES clubs(id) ON DELETE SET NULL,
    level          VARCHAR(100) NOT NULL DEFAULT 'TM',
    must_change_pw BOOLEAN      NOT NULL DEFAULT false,
    status         VARCHAR(20)  NOT NULL DEFAULT 'active',
    email          VARCHAR(254),          -- 不分大小寫唯一；Microsoft 首次登入的比對依據
    ms_sub         VARCHAR(100),          -- 綁定的 Microsoft 身分（id_token sub），唯一
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE agendas (
    id           SERIAL PRIMARY KEY,
    username     VARCHAR(50) NOT NULL REFERENCES users(username) ON DELETE CASCADE,
    data         JSONB NOT NULL,
    meeting_date DATE,
    club_id      INTEGER REFERENCES clubs(id) ON DELETE SET NULL,
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    updated_at   TIMESTAMPTZ DEFAULT NOW()
);
```

> `members` 資料表已於 migration `0005` 廢棄並刪除。

議程的 `data` JSONB 欄位包含 `themeImgUrl`，用於儲存 R2 主題圖片的公開網址。

### 其他資料表

完整欄位見各 migration 檔（每個檔案裡都有寫設計理由）。

| 資料表 | migration | 用途 |
|--------|-----------|------|
| `social_posts` | `0009`、`0012`、`0014` | 社群貼文。`kind`（promo/recap/other）、`status`、主文案 `body`、各平台版本 `variants`（JSONB）、圖片 `images`（JSONB，順序即發布順序）、發布結果 `published`（JSONB）；`agenda_id` 例會刪除時設為 NULL |
| `user_ai_credentials` | `0010` | 個人 AI 金鑰。`key_cipher` 是 Fernet 密文，`key_hint` 只存末幾碼；`(username, provider)` 唯一 |
| `ai_jobs` | `0011` | 生圖／發布工作。`status` 由 `queued` 推進，結果存 `result`；`updated_at` 用來判斷被中斷的工作 |
| `club_secrets` | `0012` | 分會層級密鑰（Meta App Secret、分會共用 AI 金鑰），加密存；不放 `clubs.settings` 是因為 `GET /api/clubs` 不需登入 |
| `club_social_accounts` | `0012` | 分會已連接的 FB 粉專／IG／Threads，長效 token 加密存，`expires_at` 用來提前警告；`(club_id, platform)` 唯一 |
| `pathways`、`pathway_projects`、`pathway_required`、`pathway_electives` | `0013`、`0025` | Pathways 目錄，見「Pathways 路徑管理」 |
| `oauth_codes` | `0015`、`0016` | MCP 授權碼（只存雜湊，5 分鐘） |
| `machines`、`machine_pairings`、`machine_tokens` | `0020` | 電子名牌。`machines`：`serial`（唯一）、`club_id`、`bound_username`、`status`（`pending`／`active`／`disabled`／`retired`）、`last_seen_at`，`0031`／`0032` 起另有型號、硬體與韌體版本、零件規格，以及 MQTT 名牌用的 `device_uuid`（公開的 deviceId，有值就是 MQTT 名牌）、`assignment_id`（這次配戴）、`profile`／`profile_revision`（要顯示的內容與版次）、`last_report`／`reported_at`；`machine_pairings`：配對中的配對碼與輪詢密鑰（只存雜湊，10 分鐘）；`machine_tokens`：名牌憑證（只存雜湊，可撤銷） |
| `machine_events` | `0031` | 機台停用、恢復、除役的紀錄：原因、說明、操作者、時間 |
| `machine_operations` | `0032` | 每次送給名牌的 `REGISTER`／`PROFILE_UPDATE`：operationId、狀態、錯誤代碼、期限 |
| `activities`、`activity_groups`、`activity_participants` | `0032` | 活動（`DRAFT`／`ACTIVE`／`FINISHED`）、多層組別、參加者與報到時間。`club_id` 是 NULL 表示跨分會（`0033`） |
| `email_campaigns`、`email_recipients` | `0034` | Email 行銷的信件（內容 `blocks`）與每位收件人的寄送狀態、點擊；後者也是寄送佇列 |
| `account_tokens` | `0035` | 重設密碼與註冊驗證信的連結（只存雜湊值） |
| `email_sender_codes` | `0035` | 分會設定寄件信箱用的驗證碼（只存雜湊值） |
| `email_contacts`、`email_suppressions`、`club_email_settings` | `0034` | 來賓名單（標籤、來源、同意時間）、退訂名單、各分會寄件信箱 |
| `badge_commands` | `0032` | 每次抽人亮燈：抽到誰、哪台名牌、狀態。`(activity_id, request_id)` 唯一，重送不會重抽 |
| `club_memberships` | `0019` | 多分會會籍：`username`、`club_id`、`role`（`club_admin`／`club_member`，在該分會的角色）。主鍵 `(username, club_id)`，刪帳號或分會時一併刪除。`users.club_id`／`users.role` 是主要分會的鏡像 |
| `oauth_refresh_tokens` | `0015`、`0016`、`0018`、`0019` | MCP 的「授權」本身。`active_club_id`：`switch_club` 選的目前分會（空值＝主要分會）。`grant_id` 固定識別碼；`token_hash` 目前這把 refresh token 的雜湊（每次使用輪換）、`prev_token_hash` 上一把（用來偵測重複使用）；`client_name` 同意時的客戶端名稱、`revoked_at` 撤銷時間、`last_used_at` 最後使用時間、`expires_at` 閒置到期（60 天，每次使用往後延） |

### users 欄位說明

| 欄位 | 說明 |
|------|------|
| `role` | `system_admin` / `club_admin` / `club_member` |
| `level` | TM 等級（`TM`、`ACB`、`DTM` 等），預設 `TM` |
| `must_change_pw` | `true` → 登入後強制導向改密碼頁；admin 建立帳號時自動設為 `true` |
| `status` | `active`（正常）/ `pending`（自行註冊或 Microsoft 申請，等待審核） |
| `password_hash` | bcrypt 雜湊；**空字串**表示沒有密碼（Microsoft 申請的帳號），帳號密碼登入一律失敗 |
| `email` | 由管理員設定，或首次用經驗證的 Microsoft 帳號登入／連結時自動帶入 |
| `ms_sub` | 綁定的 Microsoft 帳號；有值之後 Microsoft 登入只比對這欄 |

### Role 值說明

| role | 說明 |
|------|------|
| `system_admin` | 最高管理員（`admin` 帳號為唯一預設值，不可改、不可刪） |
| `club_admin` | 分會管理員，需指定 `club_id` |
| `club_member` | 一般會員（預設值） |
