# 游资龙头复盘终端 · V3 全自动云端版（GitHub Actions + GitHub Pages）

每天交易日 **18:30（北京时间）** 自动在 GitHub 云端抓取 A 股全市场盘后行情、涨停池、龙虎榜买卖前五席位、260 日均线与相对缩量特征，结合 **央国企 5 档加分** 与 **龙虎榜 T1–T4 穿透排雷**，自动产出 **一进二打板池（≤8 支）** 与 **趋势潜伏池（≤8 支）**，并同步刷新手机端网页。

---

## 目录结构

```text
├── index.html                        # 手机端 V3 终端（每次打开自动拉取最新 daily_data.json）
├── data/
│   ├── daily_data.json               # 每日 18:30 自动更新的最新复盘数据
│   ├── archive/                      # 最近 90 个交易日历史存档（手机端右上角可下拉回看）
│   ├── soe_registry.csv              # 央国企 5 档加分底表（可随时手动校准，每季度自动扩充）
│   ├── youzi_seats.json              # 一线游资 & 量化倒T席位库（可随时增补新马甲）
│   └── manual_overrides.json         # 1分钟人工终审表（辟谣黑名单/五步法逻辑加分/宏观备注）
├── scripts/
│   ├── daily_review_runner.py        # 核心盘后自动复盘脚本（支持节假日自动跳过）
│   └── build_soe_registry.py         # 全市场央国企 5 档底表构建脚本
├── .github/workflows/
│   ├── daily_review.yml              # 工作日 18:30 自动跑盘任务
│   └── update_soe.yml                # 季度同步央国企底表任务
└── requirements.txt
```

---

## 数据源说明（V3.1 起）

云端自动跑盘已切换为 **新浪财经 + 腾讯财经公开行情**（`scripts/public_market_data.py`），不再调用东方财富 push2 与 AkShare，彻底规避 GitHub Actions 共享 IP 被东方财富限流及 AkShare 接口更名问题：
- 新浪：全市场快照、行业/概念/地域成分、龙虎榜名单与营业部买卖席位
- 腾讯：四大指数与个股实时报价（含涨停价、买一封单）、前复权日线、分时封板时间

> 历史日期手动重跑时，腾讯分时接口只提供当日分时，首次封板时间/炸板次数会回退为默认值；每个交易日 18:30 定时运行时数据完整。

## 零基础 5 分钟部署教程

### 第 1 步：新建 GitHub 仓库并上传文件
1. 登录 [GitHub](https://github.com)（没有账号免费注册一个），点击右上角 **`+` → `New repository`**。
2. 仓库名填如 `dragon-review-v3`，权限选 **Public**（免费开启 GitHub Pages 必需，且不含个人隐私数据），点击 **`Create repository`**。
3. 将本压缩包解压后的 **全部文件与文件夹**（注意包含隐藏目录 `.github/`）上传到该仓库根目录并提交（Commit）。
   * *提示：如果用网页上传，直接拖拽解压后文件夹里的所有文件到上传框；如果用命令行：*
     ```bash
     git init && git add . && git commit -m "init: V3 auto review terminal"
     git branch -M main
     git remote add origin https://github.com/<你的用户名>/dragon-review-v3.git
     git push -u origin main
     ```

### 第 2 步：开启 GitHub Actions 写入权限（关键！）
1. 进入仓库顶部菜单 **`Settings` → 左侧 `Actions` → `General`**。
2. 往下滑到 **`Workflow permissions`**，勾选 **`Read and write permissions`**，点击 **`Save`**。
   * *不勾这一项，18:30 跑完脚本后无法把新的 `daily_data.json` 推送回仓库。*

### 第 3 步：开启 GitHub Pages（生成手机专属网址）
1. 进入 **`Settings` → 左侧 `Pages`**。
2. 在 **`Build and deployment` → `Source`** 选择 `Deploy from a branch`，Branch 选择 **`main`** + **`/ (root)`**，点击 **`Save`**。
3. 等待 1 分钟刷新页面，顶部会出现你的专属手机访问链接：
   `https://<你的用户名>.github.io/dragon-review-v3/`
4. 用手机 Safari / Chrome 打开这个网址，点击 **「添加到主屏幕」**，以后就跟原生 App 一样一键打开。

### 第 4 步：立即手动测试运行一次
1. 进入仓库顶部 **`Actions`** → 左侧点击 **`Daily A-Share V3 Review Auto-Runner`**。
2. 点击右侧 **`Run workflow`**（如果测试当天是周末，把 `force_run` 改成 `true` 并填一个最近交易日如 `20261218`），等待约 1–2 分钟变绿即可刷新手机网页查看自动更新结果。
3. 首次部署建议也顺手去 **`Actions` → `Quarterly SOE 5-Tier Registry Sync`** 点一次 `Run workflow`，把 `data/soe_registry.csv` 从预置核心表扩充到全市场央国企。

---

## 日常 1 分钟人工终审技巧（可选）
全自动脚本已经帮你完成了 95% 的行情、均线、缩量、封成比、龙虎榜倒 T 与央国企打分；如果某天盘后有突发辟谣小作文或重磅政策，你可以直接在手机打开 GitHub 网页编辑 **`data/manual_overrides.json`**：
* 把刚辟谣的伪龙头加入 `manual_blacklist`（一票否决）；
* 把周末重磅政策受益标的加入 `catalyst_bonus`（给五步法硬逻辑加分）；
* 再去 `Actions` 点一下 `Run workflow`，2 分钟后手机终端即刻刷新。

> **免责声明**：本项目仅用于 A 股盘后量化复盘与交易框架研究，不构成任何具体投资建议。股市有风险，入市须谨慎。
