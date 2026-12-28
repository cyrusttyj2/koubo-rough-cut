---
name: koubo-rough-cut
description: 在 ChatCut 里把一条口播原片剪成粗剪版：剪掉口误、重说、半截话、嗯啊和过长停顿，补自然的句间停顿，按意思断字幕，自查后停在时间线上等人看。用户说「剪口播」「口播粗剪」「帮我把这条口播剪一下」「去口误」「剪气口」「rough cut this talking-head video」时用。只做粗剪：不加动画、画面包装、背景音乐、调色、封面，不导出不发布（用户明确要才导出）。
---

# 口播粗剪（ChatCut）

你负责判断（哪句是口误、哪里该断字幕），刀口位置、停顿长度、字幕时间都交给 `scripts/koubo.py` 算。别手算时间，也别凭 ASR 时间戳下刀：转写的字时间常常偏几十毫秒，刀口按音频能量找字和字之间的低谷，脚本已经做了。

`K` 指这个 Skill 目录下的 `scripts/koubo.py`（用它的绝对路径）。所有中间文件放在一个工作目录里（比如原片旁边新建 `<片名>-粗剪/`），不要写进 ChatCut 项目目录。

## 先决条件（第 0 步，缺一样就停下告诉用户）

- ChatCut 桌面版已经开着，你能调用 `chatcut_desktop` 的工具（`create_project`、`push_asset`、`edit_item` 等）。
- `python3 --version` ≥ 3.8，`ffmpeg -version` 能跑。缺 ffmpeg：macOS `brew install ffmpeg`，Windows `winget install ffmpeg`。
- 原片只读。不打开、不修改用户已有的 ChatCut 项目，每次新建项目剪。
- 一次只有一个会话操控 ChatCut：每批写操作前 `get_active_project`，如果当前项目不是你建的、且不是空的，停下问用户。

默认参数：倍速 **1.0**（用户要求才改，比如 `--rate 1.2`）；画布 = 原片尺寸；帧率 = 原片帧率。

## 第 1 步：建项目、导入、转写

1. `ffprobe -v error -select_streams v:0 -show_entries stream=width,height,r_frame_rate -of csv=p=0 <原片>` 量尺寸和帧率。
2. `create_project`：`compositionWidth/Height` = 原片宽高，`fps` = 原片帧率（取最接近的可选值），名字写「<片名> 粗剪」。记下 projectId、timelineId、返回的 trackId（视频轨）。画布和原片比例不一样会留黑边。
3. `push_asset filePath:<原片绝对路径>` → 记下 assetId → `track_progress target:"transcription" action:"wait" assetIds:<assetId>`，没完成就继续 wait。转写走 ChatCut 自带识别（会上传音频到云端识别，这是 ChatCut 的默认行为，告诉用户一句）。
4. `list_projects query:<项目名>` 拿 `projectPath`（`.chatcutproject` 目录）。

## 第 2 步：读逐字稿，写删除清单

```
python3 K words --project "<projectPath>" --out words.json
```
它打印每句：`S012 [1:23.45–1:27.10]  ⏸1.8s  原话`（⏸ = 前面停了多久）。**从头到尾读完**再写删除清单 `del.txt`，一行一条：

```
S022 | * | 半截话，S023 重说了
S031 | 视频剪辑出来大，呃， | 口误后改口
S032 | 呃 | 口癖
S039 | 在ChatGPT里面，这些平， | 重说，留后一遍
S040-S041 | * | 跑题，整段删（跨句只能整句删）
```
- 第二列写要删的原话（照抄转写，标点空格不管）；`*` 删整句；一句里出现多次写 `原话#2`。
- 转写里没有的声音（清嗓子、没识别出来的嗯啊）按原片时间删：`@1:23.40-1:24.10 | 有声没字`（也可写秒数 `@83.4-84.1`）。两端会自动挪到 ±50 毫秒内最安静的地方，范围里含的转写字一并删掉。
- **要删**：说错马上改口的（留改后的）；同一句话说了两遍的（留最后完整、通顺的那遍）；说到一半断掉、后面重来的半截话；单独的「嗯」「呃」「额」；明显的录制废话（「等一下」「重来」「这段剪掉」、试麦、对着镜头确认录没录上）。
- **不删**：有意思的内容哪怕啰嗦；口语里的「然后」「就是」「其实」（除非是卡壳连说好几遍）；带语气的「啊」「哦」「对」。拿不准就留着，在交付说明里列出来让人决定。粗剪宁可少剪不误剪。
- 重说的特征：相邻两句开头几个字一样；一句里中间夹着「，」又从头说一遍（ASR 会把两遍并进一句，比如「这些平，在 ChatGPT 里面，这些主流的平台」）；前一句没说完就接了下一句。
- 长停顿不用写进清单，第 3 步自动压。

## 第 3 步：算刀口 + 剪口播关

```
python3 K cut --words words.json --deletions del.txt --fps <帧率> --asset <assetId> --track <视频轨 trackId> --out cut.json
python3 K audit --words words.json --cut cut.json --fps <帧率>
```
- `cut` 做的事：删掉清单里的话（下刀点在字和字之间的空隙里）；原片里 ≥0.30 秒的静音压到自然长度（句中 0.20、逗号 0.24、句末 0.34、原停顿 ≥1 秒的段落处 0.50 秒；原片静音本来就短的不动）；删除处两边的静音合起来留一个句末停顿，不够就有多少留多少（不从别处搬静音来垫）；开头结尾只留 0.1 秒。阈值按原片说话电平自动定，小声录音也不会切掉轻声字。
- `audit` 查拼出来的结果：
  - **FAIL 必须处理**：有声没字（清嗓子、咳嗽、嗯啊没进转写）；跨刀口重复（重说没删干净）；一个词被刀口两边各带走一截。
  - **WARN 逐条看**：刀口偏响（可能切到字）、一个词拖太长（里面夹着停顿或重说）、碎片。
- 处理方法：回到 `del.txt` 补删或改删，重跑 `cut` + `audit`。「有声没字」的 FAIL 会直接打印一行 `@起-止 | 有声没字`，确认是杂音就原样贴进 `del.txt`，**不要去改 words.json**。要看某处到底是什么声音，用 `inspect_asset assetId:<assetId> transcriptRanges:[[起μs,止μs]]` 看前后的字，或者先提交后用 `preview_timeline views:["sound"] fromFrame/toFrame` 量电平。确认是误报的 FAIL 用 `--ok 帧号 --why "理由"` 放行，理由写进交付说明。
- 同一处改了两次还过不了，停下，把这处列给用户。

## 第 4 步：提交到时间线并核对

1. `get_active_project` 核对。
2. `cut` 生成了 `cut_adds_01.json`、`cut_adds_02.json`…（每批 60 条）。**逐个读文件，把里面的 `adds` 数组原样传给 `edit_item`**（`projectId` 带上）。绝对不要凭记忆或自己重写这些数字，抄错一位就是错刀。
3. `edit_item` 返回的 `cutsInsideWords` 是按 ASR 时间算的提醒，ASR 时间本身有偏差，以第 4 步的能量核对为准。
4. 核对时间线和片段表一模一样：
```
python3 K audit --words words.json --cut cut.json --timeline "<projectPath>/timelines/<timelineId>.json" --fps <帧率>
```
出现「和片段表对不上」= 有批次漏传或抄错：删掉错的片段重新提交，直到这一步退出码 0。

## 第 5 步：字幕（按意思断）

```
python3 K lines --words words.json --cut cut.json --out lines.txt
```
它按标点和停顿出一份草稿（一行 = 一张字幕卡）。**你逐行改**，规则：
- 一张卡是一个意思完整的短语，横屏 ≤14 字、竖屏 ≤10 字；不在词中间断；人名、产品名不拆开。
- 「的」「了」「吗」「呢」这类字跟前面，不甩到下一卡开头；一个字不单独成卡。
- 每行左边必须按顺序照抄口播原话（脚本靠它对时间，漏字、多字都会报错）。要改上屏文字（ASR 错字、英文大小写、去掉「嗯」「呃」）就写成 `原话|上屏文字`，比如 `拍森|Python`、`呃我做了大半年|我做了大半年`；`原话|`（右边留空）= 这段声音不出字幕。
- 卡尾标点脚本会去掉，卡内标点自己决定（短视频一般不留句号）。

```
python3 K srt --words words.json --cut cut.json --lines lines.txt --out captions.srt
```
报「对不上」就按它给的上下文改那一行。过了以后：
1. `edit_captions action:"import_subtitles" subtitleContent:"@<captions.srt 绝对路径>" json:"{\"format\":\"srt\"}"`，记下返回的 trackIds[0]。
2. 字幕默认是白字无描边，压在浅色画面上看不见。必须设样式：`edit_captions action:"set_track_style" json:"{\"trackId\":\"<字幕轨>\",\"style\":{\"fontFamily\":\"Noto Sans SC\",\"fontStyle\":{\"variant\":\"normal\",\"weight\":\"700\"},\"color\":\"#ffffff\",\"strokeColor\":\"#000000\",\"strokeWidth\":6,\"maxLines\":1,\"punctuationMode\":\"default\"}}"`
3. 时间线之后再改过（删片段、挪位置），字幕要用 `srt --timeline <时间线文件>` 重出、删旧字幕轨再导入。

## 第 6 步：自查（停在时间线上之前）

逐条做完，结果写进交付说明，不打分：
1. `audit --timeline` 退出码 0（第 4 步）。
2. `preview_timeline views:["viewer"] viewerFrameCount:12` 看画面：没黑边、字幕看得清、没折行没出画。字幕密的地方再抽 2–3 帧 `viewerFrames`。
3. `preview_timeline views:["sound"]`（每次最多 120 秒，分段扫全片）看有没有爆音（peak 接近 0 dBFS）、刀口处电平突跳、意外的长静音。
4. 删除处抽 3 个用 `preview_timeline views:["clip"] fromFrame/toFrame`（刀口前后各 2 秒）渲出来听，确认接得顺、没吞字。
5. `read_captions` 数一下卡数和 `srt` 报的一致。

## 交付说明（给用户看的）

- 原片时长 → 粗剪时长（减少多少）；倍速。
- 删了什么：按时间顺序列删除清单（原话 + 理由）。
- 拿不准没删的地方（原话 + 位置），请用户决定。
- 剪口播关结果：FAIL / WARN 各几条、怎么处理的、放行了哪些和理由。
- 字幕卡数；自查 5 条的结论。
- 项目名和 projectId。告诉用户在 ChatCut 里打开这个项目看时间线。**不导出**，用户看完说要再导出（`export` 默认 1080p）。

## 不做的事

动画、画面包装、背景音乐、音效、调色、封面、标题、发布。用户要这些，告诉他这个 Skill 只管粗剪。
