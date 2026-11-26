# B 站课件知识点笔记

一份给 AI 助手用的 skill：当用户发来 B 站课程、讲座或考前串讲视频链接时，按统一流程提取课件与知识点，整理成可复习的笔记。

尤其适用于没有字幕、以 PPT 或板书为主的长视频。

## 文件

- [`SKILL.md`](./SKILL.md)：完整做法（解析链接与元数据、优先字幕、播放被拦时的处理、课件抽帧合并、按需语音转写、笔记整理与交付标准）
- [`scripts/`](./scripts/)：可在本地运行的辅助脚本（短链与元数据 / 字幕探测、本地视频课件抽帧、音轨分离）
- [`requirements.txt`](./requirements.txt)：抽帧脚本所需的 Python 依赖

在支持 skill 的助手里，把 `SKILL.md` 放到对应的 skills 目录即可使用。脚本用法见下方。

## 使用

### 环境

- Python 3.10+
- [ffmpeg](https://ffmpeg.org/)（`extract_slides.py` 与 `remux_audio.py` 需要，并建议同时安装 `ffprobe`）
- 安装 Python 依赖：

```bash
pip install -r requirements.txt
```

目前只需 Pillow，用于比较相邻帧、合并同一页课件。

### 1. 解析链接、元数据与字幕

```bash
python3 scripts/bili_meta.py https://b23.tv/g8bl43J
python3 scripts/bili_meta.py BV1hxyyzuE6v
python3 scripts/bili_meta.py BV1hxyyzuE6v --cid 43921703475
python3 scripts/bili_meta.py BV1hxyyzuE6v --json meta.json
```

- 支持 BV 号、av 号、`b23.tv` 短链和普通视频链接。
- 会打印 BV 号、标题、UP 主、时长、分 P（含 cid），并查询官方 `player/v2` 字幕列表。
- 列表为空时，会根据 `need_login_subtitle` 区分「未发布字幕」和「可能是登录墙」，不会把弹幕当成字幕。
- `--cid` / `--page N` 指定要探测的分 P；`--all-pages` 查询全部；`--json` 把结果存成文件（`-` 表示打到标准输出）。

官方页面和 `web-interface/view` 在部分网络（尤其云端 IP）会返回 HTTP 412。脚本**不会绕过**该拦截：短链仍可从重定向得到 BV 号；若 `player/pagelist`、`player/v2` 等接口仍可用，会继续补全分 P 和字幕。标题、UP 主在 view 被拦时，会尝试用公开搜索等官方接口回退，并在报告里写明字段来源。

### 2. 从本地视频抽取课件页

```bash
python3 scripts/extract_slides.py lecture.mp4 -o out/slides
python3 scripts/extract_slides.py lecture.mp4 -o out/slides --interval 2 --threshold 5
```

只处理**已经保存在本地的视频**，不会下载。默认每 1 秒抽一帧（可用 `--interval` 改为 2 秒等），用灰度 MAD 合并近似重复画面，使同一印刷页只保留一条：时间戳取该页**首次出现**，图片取组内变化最大的一帧（通常批注更完整）。

输出目录中会生成：

- `slides/`：独特课件页图片
- `slides.tsv`：机器可读清单（首次时间、选用帧时间、MAD、文件名）
- `slides.md`：带预览的 Markdown 清单

常用参数：`--threshold` 切页阈值（默认 5.0，偏大则更容易把相邻页合并）；`--keep-raw` 保留全部抽样帧；`-v` 打印每帧 MAD，便于调阈值。

### 3. 从本地文件分离音轨（不转码）

```bash
python3 scripts/remux_audio.py lecture.mp4
python3 scripts/remux_audio.py lecture.mp4 -o lecture-audio.m4a
```

相当于 `ffmpeg -vn -c:a copy`。默认输出为 `<文件名>-audio.<按编码选择的后缀>`；若目标已存在，需加 `--force` 才会覆盖。

### 关于下载与 HTTP 412

本仓库的脚本不会登录、不会保存 cookies 或 playurl，也不能可靠地绕过访问拦截。

- 云端或部分网络下，官网页面和部分接口会返回 HTTP 412。这是环境限制，不是脚本漏了某一步。
- 若你本机已经能正常播放该视频，可以从**自己的播放会话**得到官方播放地址，再用 `curl` 或 `ffmpeg` 自行保存音视频。
- 课件抽帧与音轨分离都针对你已经保存到本地的文件。不要把下载下来的课程音视频提交进本仓库。

## 范围

本仓库只包含整理方法和辅助脚本，不包含任何课程视频、音频、课件截图或整理后的笔记。材料仅供个人学习整理使用，不要把逐字讲义做成可再分发的完整复制。

## 许可

欢迎直接使用或改写成自己的 skill。引用时请保留对本仓库的说明。
