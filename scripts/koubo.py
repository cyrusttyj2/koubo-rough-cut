#!/usr/bin/env python3
"""koubo.py — 口播粗剪的计算部分（ChatCut 里剪口播用）。AI 只做判断（哪句是口误、字幕怎么断），算刀口、对时间都交给这里。

只用 Python 3.8+ 标准库，外加系统里的 ffmpeg。不联网，不改原片，只写你指定的输出文件。

子命令（每个都有 --help）：
  words    读 ChatCut 的转写文件，给每句编号（S001…）打出逐字稿，存 words.json
  cut      按删除清单 + 音频能量切掉口误 / 重说 / 长停顿，补自然的句间停顿，出片段表和 edit_item 参数
  audit    剪口播关：查拼出来的口播有没有漏剪的重说、清嗓子、切到字的刀口（可查 cut 结果，也可查 ChatCut 时间线文件）
  lines    按标点出一份字幕断句草稿（一行一张卡），给 AI 按意思改
  srt      把断好的字幕行对回时间线，出 SRT（edit_captions import_subtitles 用）

典型顺序：words → (AI 写删除清单) → cut → audit → 提交到 ChatCut → audit --timeline → lines → (AI 改断句) → srt
"""
import argparse
import array
import glob
import json
import math
import os
import re
import subprocess
import sys

HOP = 0.01            # 包络 10ms 一格
WIN = 0.02            # 20ms 窗
PUNCT = r"[\s，。、！？：；,.!?:;\"'“”‘’…—\-（）()《》·~～]"
SENT_END = "。！？!?…"
COMMA = "，,、；;：:"


def die(msg, code=2):
    print("❌ " + msg, file=sys.stderr)
    sys.exit(code)


def norm(s):
    return re.sub(PUNCT, "", s).lower()


# ---------------------------------------------------------------- 音频

class Audio:
    """16kHz 单声道的能量包络（dB）和前缀能量和，用来找静音、量刀口。"""

    def __init__(self, media):
        if not os.path.isfile(media):
            die("原片不存在：%s" % media)
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", media, "-vn", "-ac", "1", "-ar", "16000",
                                "-f", "s16le", "-"], capture_output=True)
        except FileNotFoundError:
            die("找不到 ffmpeg。macOS: brew install ffmpeg；Windows: winget install ffmpeg；Linux: apt install ffmpeg")
        if r.returncode != 0 or not r.stdout:
            die("ffmpeg 读不到音频：%s" % r.stderr.decode("utf-8", "ignore")[:300])
        x = array.array("h")
        x.frombytes(r.stdout[: len(r.stdout) // 2 * 2])
        self.sr = 16000
        self.n = len(x)
        self.dur = self.n / self.sr
        c = array.array("d", [0.0]) * (self.n + 1)
        acc = 0.0
        k = 1
        for v in x:
            acc += v * v
            c[k] = acc
            k += 1
        self.c = c
        h, w = int(self.sr * HOP), int(self.sr * WIN)
        m = max(0, (self.n - w) // h)
        sc = 32768.0 * 32768.0
        self.env = [10 * math.log10((c[i * h + w] - c[i * h]) / w / sc + 1e-12) for i in range(m)]
        if not self.env:
            die("原片太短或没有声音")
        s = sorted(self.env)
        self.p90 = s[int(len(s) * 0.9)]

    def db(self, t0, t1):
        i = max(0, int(t0 * self.sr))
        j = min(self.n, max(i + 1, int(t1 * self.sr)))
        return 10 * math.log10((self.c[j] - self.c[i]) / max(1, j - i) / (32768.0 * 32768.0) + 1e-12)

    def idx(self, t):
        return max(0, min(len(self.env) - 1, int(round(t / HOP))))

    def valley(self, t, span=0.08):
        """t 附近 ±span 内能量最低的点（刀口挪到字和字之间的低谷）。"""
        i0, i1 = self.idx(t - span), self.idx(t + span)
        i = min(range(i0, i1 + 1), key=lambda k: self.env[k])
        return i * HOP + WIN / 2

    def silences(self, t0, t1, thr, min_len):
        """[t0, t1) 里低于 thr、长度 ≥ min_len 的静音段。"""
        out, i, i1 = [], self.idx(t0), self.idx(t1)
        while i < i1:
            if self.env[i] < thr:
                j = i
                while j < i1 and self.env[j] < thr:
                    j += 1
                a, b = max(t0, i * HOP + WIN / 2), min(t1, j * HOP + WIN / 2)
                if b - a >= min_len:
                    out.append((a, b))
                i = j
            else:
                i += 1
        return out

    def voiced_secs(self, t0, t1, thr):
        return sum(HOP for k in range(self.idx(t0), self.idx(t1)) if self.env[k] > thr)


def thresholds(au, sil=None, audit=None):
    """静音阈值 = 说话电平 p90 − 22dB；刀口阈值 = p90 − 14dB。按原片实际电平自动定，小声录音也不会切掉轻声字。"""
    return (sil if sil is not None else round(au.p90 - 22, 1)), (audit if audit is not None else round(au.p90 - 14, 1))


# ---------------------------------------------------------------- 转写

def find_transcript(project, asset):
    pj = os.path.join(project, "project.json")
    if not os.path.isfile(pj):
        die("%s 里没有 project.json（要传 .chatcutproject 目录，list_projects 的 projectPath）" % project)
    paths = [x["resourcePath"] for x in json.load(open(pj, encoding="utf-8")).get("transcriptionAssets", [])]
    if asset:
        paths = [p for p in paths if os.path.basename(p).startswith(asset)]
    if not paths:
        die("项目里没有%s的转写（先等 track_progress target:transcription 完成）" % ("这个素材" if asset else "任何素材"))
    if len(paths) > 1:
        die("项目里有 %d 份转写，用 --asset 指定素材 ID：%s" % (len(paths), [os.path.basename(p)[:10] for p in paths]))
    aid = os.path.splitext(os.path.basename(paths[0]))[0]
    media = None
    for kind in ("video", "audio"):
        f = os.path.join(project, "assets", kind, aid + ".json")
        if os.path.isfile(f):
            p = json.load(open(f, encoding="utf-8")).get("path", "")
            media = p if os.path.isabs(p) else os.path.join(project, p)
    return os.path.join(project, paths[0]), aid, media


def load_words(path):
    w = json.load(open(path, encoding="utf-8"))
    if "words" not in w:
        die("%s 不是 words 子命令的输出" % path)
    return w


# ---------------------------------------------------------------- words

def cmd_words(a):
    if a.transcript:
        tpath, aid, media = a.transcript, os.path.splitext(os.path.basename(a.transcript))[0], None
    else:
        tpath, aid, media = find_transcript(a.project, a.asset)
    t = json.load(open(tpath, encoding="utf-8"))
    words, sents = [], []
    for u in t.get("utterances", []):
        toks = [x for x in u.get("tokens", []) if x.get("text", "").strip() and not re.match(r"^\[.*\]$", x["text"].strip())]
        if not toks:
            continue
        sid = len(sents) + 1
        i0 = len(words)
        for x in toks:
            words.append([x["start"] / 1e6, x["end"] / 1e6, x["text"].strip(), sid])
        txt = u.get("text", "").strip() or "".join(x["text"] for x in toks)
        sents.append({"id": sid, "start": words[i0][0], "end": words[-1][1], "text": txt, "w0": i0, "w1": len(words)})
    if not words:
        die("转写里没有字")
    out = {"assetId": aid, "media": a.media or media, "transcript": os.path.abspath(tpath), "words": words, "sentences": sents}
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False)
    for s in sents:
        gap = s["start"] - (sents[s["id"] - 2]["end"] if s["id"] > 1 else 0)
        mark = "  ⏸%.1fs" % gap if gap >= 1.0 else ""
        print("S%03d [%s–%s]%s  %s" % (s["id"], mmss(s["start"]), mmss(s["end"]), mark, s["text"]))
    print("\n共 %d 句 %d 字，原片说话部分 %s–%s；已存 %s" % (len(sents), len(words), mmss(words[0][0]), mmss(words[-1][1]), a.out))
    if not out["media"]:
        print("⚠️ 没找到原片路径，后面 cut / audit 要加 --media")


def mmss(t):
    return "%d:%05.2f" % (t // 60, t % 60)


# ---------------------------------------------------------------- 删除清单

def parse_deletions(path, W):
    """删除清单一行一条：  S012 | 要删的原话 | 理由
    原话写 * 表示整句删；原话在句子里出现多次时写 原话#2 指第几次。原话按转写里的字匹配（标点、空格、大小写不管）。
    要跨句删，写成  S012-S014 | * | 理由 。
    转写里没有字的声音（清嗓子、咳嗽、没识别出来的嗯）按原片时间删：  @1:23.40-1:24.10 | 理由 （也可写秒数 @83.4-84.1；
    audit 报「有声没字」时会直接给出这一行）。以 # 开头的行是注释。
    返回 (按字删的 [(首字, 末字, 理由, 原行)], 按时间删的 [(起秒, 止秒, 理由, 原行)])。"""
    sents = {s["id"]: s for s in W["sentences"]}
    words = W["words"]
    out, timed = [], []
    for n, ln in enumerate(open(path, encoding="utf-8"), 1):
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts = [p.strip() for p in ln.split("|")]
        if parts[0].startswith("@"):
            m = re.fullmatch(r"@\s*([\d:.]+)\s*-\s*([\d:.]+)", parts[0])
            if not m:
                die("删除清单第 %d 行时间写错了（要 @1:23.40-1:24.10 或 @83.4-84.1）：%s" % (n, ln))
            t0, t1 = parse_time(m.group(1)), parse_time(m.group(2))
            if t1 <= t0:
                die("删除清单第 %d 行止点要大于起点：%s" % (n, ln))
            timed.append((t0, t1, parts[1] if len(parts) > 1 else "", ln))
            continue
        if len(parts) < 2:
            die("删除清单第 %d 行格式不对（要 S012 | 原话或* | 理由）：%s" % (n, ln))
        m = re.fullmatch(r"S(\d+)(?:\s*-\s*S(\d+))?", parts[0], re.I)
        if not m:
            die("删除清单第 %d 行句号写错了：%s" % (n, parts[0]))
        s0, s1 = int(m.group(1)), int(m.group(2) or m.group(1))
        if s0 not in sents or s1 not in sents or s1 < s0:
            die("删除清单第 %d 行句号不存在：%s" % (n, parts[0]))
        why = parts[2] if len(parts) > 2 else ""
        if parts[1] == "*":
            out.append((sents[s0]["w0"], sents[s1]["w1"] - 1, why, ln))
            continue
        if s0 != s1:
            die("删除清单第 %d 行：跨句只能整句删（原话写 *）" % n)
        s = sents[s0]
        occ = 1
        target = parts[1]
        mm = re.match(r"^(.*)#(\d+)$", target)
        if mm:
            target, occ = mm.group(1), int(mm.group(2))
        tgt = norm(target)
        if not tgt:
            die("删除清单第 %d 行原话是空的" % n)
        # 按字展开：每个字记它属于哪个 token
        chars, owner = [], []
        for wi in range(s["w0"], s["w1"]):
            for ch in norm(words[wi][2]):
                chars.append(ch)
                owner.append(wi)
        stream = "".join(chars)
        pos, k = -1, 0
        for _ in range(occ):
            pos = stream.find(tgt, k)
            if pos < 0:
                break
            k = pos + 1
        if pos < 0:
            die("删除清单第 %d 行：S%03d 里找不到第 %d 处「%s」。这句转写是：%s" % (n, s0, occ, target, s["text"]))
        w_a, w_b = owner[pos], owner[pos + len(tgt) - 1]
        if (pos > 0 and owner[pos - 1] == w_a) or (pos + len(tgt) < len(owner) and owner[pos + len(tgt)] == w_b):
            print("⚠️ 删除清单第 %d 行「%s」只占了一个词的一部分，按整词删：%s" % (
                n, target, "".join(words[i][2] for i in range(w_a, w_b + 1))))
        out.append((w_a, w_b, why, ln))
    return sorted(out), sorted(timed)


def parse_time(x):
    if ":" in x:
        m, sec = x.split(":", 1)
        return int(m) * 60 + float(sec)
    return float(x)


# ---------------------------------------------------------------- cut

def cmd_cut(a):
    W = load_words(a.words)
    media = a.media or W.get("media")
    if not media:
        die("要 --media 原片路径")
    au = Audio(media)
    words = W["words"]
    sil, audit = thresholds(au, a.sil, a.audit)
    print("原片 %s；说话电平 p90 %.1f dB → 静音阈值 %.1f dB，刀口阈值 %.1f dB" % (mmss(au.dur), au.p90, sil, audit))
    if au.p90 < -30:
        print("⚠️ 原片偏小声（p90 < −30 dB），阈值已跟着降；成片可能要加增益")

    dels, timed = parse_deletions(a.deletions, W) if a.deletions else ([], [])
    deleted = set()
    for w_a, w_b, _, _ in dels:
        deleted.update(range(w_a, w_b + 1))
    timed_hits = []
    for t0, t1, _, ln in timed:
        hit = [k for k, w in enumerate(words) if t0 <= (w[0] + w[1]) / 2 < t1]
        if hit:
            print("ℹ️ %s 里含转写的字「%s」，一并删掉" % (ln.split("|")[0].strip(), "".join(words[k][2] for k in hit)))
        deleted.update(hit)
        timed_hits.append((t0, t1))

    # 删除区（源时间）：从被删第一个字前面那个空隙的中点，到最后一个字后面那个空隙的中点；没空隙就落到能量谷
    def gap_cut(i_left, i_right):
        """i_left 是左边保留的字，i_right 是右边的字（可越界），返回空隙里的下刀点。"""
        L = words[i_left][1] if i_left >= 0 else 0.0
        R = words[i_right][0] if i_right < len(words) else au.dur
        if R - L >= 0.06:
            return (L + R) / 2
        return au.valley((L + R) / 2)

    ranges = []
    i = 0
    while i < len(words):
        if i in deleted:
            j = i
            while j + 1 < len(words) and (j + 1) in deleted:
                j += 1
            ranges.append([gap_cut(i - 1, i), gap_cut(j, j + 1)])
            i = j + 1
        else:
            i += 1
    # 按时间删的：和按字删一样，下刀点放在两边空隙的中点（声音前后的静音一起交给后面的停顿逻辑）
    for t0, t1 in timed_hits:
        L = max([w[1] for k, w in enumerate(words) if k not in deleted and w[1] <= t0 + 0.02] or [0.0])
        R = min([w[0] for k, w in enumerate(words) if k not in deleted and w[0] >= t1 - 0.02] or [au.dur])
        r0 = (L + t0) / 2 if t0 - L >= 0.06 else au.valley(t0, 0.05)
        r1 = (t1 + R) / 2 if R - t1 >= 0.06 else au.valley(t1, 0.05)
        ranges.append([r0, max(r1, r0 + 0.01)])
    ranges = sorted(ranges)

    kept_words = [k for k in range(len(words)) if k not in deleted]
    if not kept_words:
        die("全删光了")
    head = max(0.0, words[kept_words[0]][0] - 0.3)
    tail = min(au.dur, words[kept_words[-1]][1] + 0.4)
    # 开头结尾按能量再收一下：第一个字前、最后一个字后的静音只留 pad
    hs = au.silences(head, words[kept_words[0]][0] + 0.05, sil, 0.0)
    if hs and hs[0][0] <= head + 0.02:
        head = max(head, hs[0][1] - a.pad)
    ts = au.silences(words[kept_words[-1]][1] - 0.05, tail, sil, 0.0)
    if ts and ts[-1][1] >= tail - 0.02:
        tail = min(tail, ts[-1][0] + a.pad * 3)

    keeps, cur = [], head
    for r0, r1 in ranges:
        if r1 <= head or r0 >= tail:
            continue
        if r0 > cur:
            keeps.append([cur, r0])
        cur = max(cur, r1)
    if tail > cur:
        keeps.append([cur, tail])

    def last_word_before(t):
        k = None
        for idx in kept_words:
            if (words[idx][0] + words[idx][1]) / 2 < t:
                k = idx
            else:
                break
        return k

    def pause_target(t_end_of_speech, orig_gap):
        """这个停顿该留多长：段落 > 句末 > 逗号 > 句中。"""
        if orig_gap >= a.para_gap:
            return a.para_pause, "段落"
        k = last_word_before(t_end_of_speech + 0.05)
        if k is not None:
            s = W["sentences"][words[k][3] - 1]
            is_last = (k == s["w1"] - 1)
            ch = words[k][2][-1:]
            if ch in SENT_END or (is_last and s["text"][-1:] in SENT_END):
                return a.sent_pause, "句末"
            if ch in COMMA or is_last:
                return a.comma_pause, "逗号"
        return a.min_pause, "句中"

    # 每个保留区里：长静音压到目标停顿
    pieces = []                 # [起, 止, 左边留的静音, 右边留的静音]
    stats = {"段落": 0, "句末": 0, "逗号": 0, "句中": 0}
    for ka, kb in keeps:
        runs = au.silences(ka, kb, sil, 0.0)
        s = ka
        lead = 0.0
        if runs and runs[0][0] <= ka + 0.01:      # 保留区开头的静音，留到拼接时再决定
            lead = runs[0][1] - ka
            runs = runs[1:]
        trail = 0.0
        if runs and runs[-1][1] >= kb - 0.01:
            trail = kb - runs[-1][0]
            runs = runs[:-1]
        for r0, r1 in runs:
            if r1 - r0 < a.min_sil:
                continue
            tgt, kind = pause_target(r0, r1 - r0)
            if r1 - r0 <= tgt + 0.02:
                continue
            stats[kind] += 1
            pieces.append([s, r0 + tgt / 2, lead, None])
            lead = None
            s = r1 - tgt / 2
        pieces.append([s, kb, lead, trail])

    # 拼接处（删除区两边）：两边静音加起来留到目标停顿；一边不够另一边多留，不越过删除区
    segs = []
    short_joints = []
    for n, (s, e, lead, trail) in enumerate(pieces):
        segs.append([s, e, lead, trail])
    for n in range(len(segs)):
        s, e, lead, trail = segs[n]
        if lead is not None and n == 0:
            segs[n][0] = s + max(0.0, lead - a.pad)
        if trail is not None and n == len(segs) - 1:
            segs[n][1] = e - max(0.0, trail - a.pad)
    joints = 0
    for n in range(len(segs) - 1):
        L, R = segs[n], segs[n + 1]
        if L[3] is None or R[2] is None:
            continue
        joints += 1
        avail_l, avail_r = L[3], R[2]
        tgt, kind = pause_target(L[1] - avail_l, avail_l + avail_r)
        if kind == "段落":
            tgt = a.sent_pause            # 删掉的内容两边不按原停顿长度算段落
            kind = "句末"
        keep_l = min(avail_l, tgt / 2)
        keep_r = min(avail_r, tgt - keep_l)
        keep_l = min(avail_l, tgt - keep_r)
        L[1] = L[1] - (avail_l - keep_l)
        R[0] = R[0] + (avail_r - keep_r)
        if keep_l + keep_r < tgt - 0.05 and kind == "句末":
            short_joints.append((L[1], keep_l + keep_r))

    segs = [[round(s, 3), round(e, 3)] for s, e, _, _ in segs if e - s >= 0.12]
    # 合并重叠 / 首尾相接的片段
    merged = []
    for s, e in segs:
        if merged and s <= merged[-1][1] + 0.005:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    segs = merged

    # 刀口审计：刀口前后 20ms 的电平高于阈值 = 可能切到字
    bad = []
    for k, (s, e) in enumerate(segs):
        for t, side in ((s, "入"), (e, "出")):
            if (side == "入" and k == 0) or (side == "出" and k == len(segs) - 1):
                continue
            d = au.db(t - 0.02, t + 0.02)
            if d > audit:
                bad.append("第 %d 段%s点（原片 %s）%.1f dB > %.1f dB，可能切到字" % (k + 1, side, mmss(t), d, audit))

    src = sum(e - s for s, e in segs)
    fps, rate = a.fps, a.rate
    # 时间线帧：按累计时长取整，避免逐段四舍五入累积漂移
    frames, acc = [], 0.0
    for s, e in segs:
        f0 = int(round(acc / rate * fps))
        acc += e - s
        f1 = int(round(acc / rate * fps))
        frames.append([f0, max(1, f1 - f0)])
    total_f = frames[-1][0] + frames[-1][1]
    print("删除清单 %d 条（按时间删 %d 条）；压停顿：段落 %d、句末 %d、逗号 %d、句中 %d 处；拼接处 %d 个" % (
        len(dels) + len(timed), len(timed), stats["段落"], stats["句末"], stats["逗号"], stats["句中"], joints))
    print("片段 %d 段；保留源时长 %s，%.2f 倍速后 %s（原片 %s，减少 %.0f%%）" % (
        len(segs), mmss(src), rate, mmss(total_f / fps), mmss(au.dur), 100 * (1 - total_f / fps / au.dur)))
    if short_joints:
        print("ℹ️ %d 个删除拼接处原片没有足够静音，句末停顿短于 %.2fs（不插别处的静音）：%s" % (
            len(short_joints), a.sent_pause, "，".join("%s(%.2fs)" % (mmss(t), p) for t, p in short_joints[:8])))
    print("刀口审计：%s" % ("全部在字和字之间" if not bad else "%d 处要听" % len(bad)))
    for b in bad:
        print("  ⚠️", b)

    out = {"assetId": W.get("assetId"), "media": media, "rate": rate, "fps": fps,
           "thresholds": {"p90": round(au.p90, 1), "sil": sil, "audit": audit},
           "segments": segs, "frames": frames, "durationFrames": total_f,
           "deletions": [{"words": [w_a, w_b], "text": "".join(words[k][2] for k in range(w_a, w_b + 1)),
                          "src": [words[w_a][0], words[w_b][1]], "line": ln} for w_a, w_b, _, ln in dels]
                         + [{"words": None, "text": "", "src": [t0, t1], "line": ln} for t0, t1, _, ln in timed]}
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("片段表 → %s" % a.out)

    if a.asset or a.track:
        if not (a.asset and a.track):
            die("--asset 和 --track 要一起给")
        adds = []
        for (s, e), (f0, nf) in zip(segs, frames):
            it = {"type": "video", "assetId": a.asset, "trackId": a.track, "startFrame": f0,
                  "durationFrames": nf, "sourceIn": int(round(s * 1e6))}
            if abs(rate - 1.0) > 1e-6:
                it["playbackRate"] = rate
            adds.append(it)
        base = os.path.splitext(a.out)[0]
        files = []
        for k in range(0, len(adds), a.batch):
            f = "%s_adds_%02d.json" % (base, k // a.batch + 1)
            json.dump({"adds": adds[k:k + a.batch]}, open(f, "w", encoding="utf-8"), ensure_ascii=False)
            files.append(f)
        print("edit_item adds %d 条，分 %d 批 → %s（片长 %d 帧）" % (len(adds), len(files), "、".join(files), total_f))


# ---------------------------------------------------------------- audit

def segments_from_timeline(tl_path, asset, fps, track):
    tl = json.load(open(tl_path, encoding="utf-8"))
    items = [i for i in tl.get("audioItems", []) if i.get("assetId") == asset and not i.get("muted") and i.get("enabled", True)]
    if track:
        items = [i for i in items if i["trackId"].startswith(track)]
    if not items:
        die("时间线上找不到这个素材的音频片段（assetId %s）" % asset)
    by = {}
    for i in items:
        by.setdefault(i["trackId"], []).append(i)
    items = sorted(max(by.values(), key=len), key=lambda i: i["startFrame"])
    segs, frames, rate = [], [], None
    for i in items:
        r = (i.get("speed") or {}).get("rate") or i.get("playbackRate") or 1.0
        rate = rate or r
        s = i.get("sourceIn", 0) / 1e6
        segs.append([s, s + i["durationFrames"] / fps * r])
        frames.append([i["startFrame"], i["durationFrames"]])
    return {"segments": segs, "frames": frames, "rate": rate, "fps": fps}


def cmd_audit(a):
    W = load_words(a.words)
    media = a.media or W.get("media")
    if not media:
        die("要 --media 原片路径")
    mismatch = []
    if a.timeline:
        C = segments_from_timeline(a.timeline, W["assetId"], a.fps, a.track)
        src_name = "时间线 " + os.path.basename(a.timeline)
        if a.cut:      # 两个都给：核对提交到 ChatCut 的和片段表是不是一模一样（防止抄 JSON 抄错、漏提交一批）
            P = json.load(open(a.cut, encoding="utf-8"))
            want = [(f[0], f[1], round(s[0], 2)) for s, f in zip(P["segments"], P["frames"])]
            got = [(f[0], f[1], round(s[0], 2)) for s, f in zip(C["segments"], C["frames"])]
            ws, gs = set(want), set(got)
            for x in sorted(ws - gs):
                mismatch.append("片段表里有、时间线上没有：帧 %d 起 %d 帧（原片 %s）" % (x[0], x[1], mmss(x[2])))
            for x in sorted(gs - ws):
                mismatch.append("时间线上有、片段表里没有：帧 %d 起 %d 帧（原片 %s）" % (x[0], x[1], mmss(x[2])))
    elif a.cut:
        C = json.load(open(a.cut, encoding="utf-8"))
        src_name = "片段表 " + os.path.basename(a.cut)
    else:
        die("要 --cut 片段表 或 --timeline 时间线文件")
    au = Audio(media)
    sil, thr = thresholds(au, a.sil, a.audit)
    words = W["words"]
    segs, frames, fps = C["segments"], C["frames"], C["fps"]
    rate = C.get("rate") or 1.0

    def kept(s0, s1):
        return [w for w in words if s0 <= (w[0] + w[1]) / 2 < s1]

    def tl_frame(k, t):
        return frames[k][0] + int(round((t - segs[k][0]) / rate * fps))

    out = []
    for k, (s0, s1) in enumerate(segs):
        ws = kept(s0, s1)
        # 有声没字：一段人声里大部分没有字（清嗓子、咳嗽、嗯啊、吸气）
        i, i1 = au.idx(s0), au.idx(s1)
        while i < i1:
            if au.env[i] > sil:
                j = i
                while j < i1 and au.env[j] > sil:
                    j += 1
                t0, t1 = i * HOP, j * HOP
                cov = sum(max(0, min(w[1], t1) - max(w[0], t0)) for w in words)
                if t1 - t0 - cov >= 0.2 and cov < 0.3 * (t1 - t0):
                    out.append((tl_frame(k, t0), "FAIL", "有声没字 %.2fs（原片 %s–%s）：多半是清嗓子 / 咳嗽 / 嗯啊，确认后在删除清单加一行  @%s-%s | 有声没字" % (
                        t1 - t0, mmss(t0), mmss(t1), mmss(t0), mmss(t1))))
                i = j
            i += 1
        for w in ws:
            ov = min(w[1], s1) - max(w[0], s0)
            nch = max(1, len(norm(w[2])))
            if ov > 0.5 and ov / nch > 0.6:
                out.append((tl_frame(k, max(w[0], s0)), "WARN", "「%s」占了 %.1f 秒，里面多半夹着停顿或拖音，听一下" % (w[2], ov)))
        if frames[k][1] < 0.6 * fps and 0 < k < len(segs) - 1:
            out.append((frames[k][0], "WARN", "碎片 %.2f 秒「%s」：确认不是口误残音" % (frames[k][1] / fps, "".join(w[2] for w in ws))))
        if k + 1 < len(segs):
            b0, b1 = segs[k + 1]
            fb = frames[k + 1][0]
            if abs(b0 - s1) < 1.5 / fps:
                continue                   # 原片连着的，不是刀口
            if au.db(s1 - 0.02, s1 + 0.02) > thr:
                out.append((fb, "WARN", "刀口偏响：前一段结尾（原片 %s）落在连着的话里，听接得顺不顺" % mmss(s1)))
            if au.db(b0 - 0.02, b0 + 0.02) > thr:
                out.append((fb, "WARN", "刀口偏响：后一段开头（原片 %s）落在连着的话里，听接得顺不顺" % mmss(b0)))
            for w in words:
                if min(w[1], s1) - max(w[0], s0) >= 0.08 and min(w[1], b1) - max(w[0], b0) >= 0.08 \
                        and au.voiced_secs(max(w[0], s0), min(w[1], s1), sil) >= 0.1 \
                        and au.voiced_secs(max(w[0], b0), min(w[1], b1), sil) >= 0.1:
                    out.append((fb, "FAIL", "同一个词「%s」被刀口两边各带走一截（原片 %s–%s）：多半是重说，留一遍" % (w[2], mmss(w[0]), mmss(w[1]))))
            tail = norm("".join(w[2] for w in ws))[-4:]
            head = norm("".join(w[2] for w in kept(b0, b1)))[:4]
            for L in (4, 3, 2):
                if len(tail) >= L and tail[-L:] == head[:L]:
                    out.append((fb, "FAIL", "跨刀口重复「%s」：前一段结尾和后一段开头说了同样的话，重说没删干净" % tail[-L:]))
                    break

    # 成片停顿统计（按能量）：拼出来以后的静音长度
    pauses = []
    run = 0.0
    for k, (s0, s1) in enumerate(segs):
        for i in range(au.idx(s0), au.idx(s1)):
            if au.env[i] < sil:
                run += HOP / rate
            else:
                if run > 0:
                    pauses.append(run)
                run = 0.0
    total = frames[-1][0] + frames[-1][1]
    mins = total / fps / 60
    long_p = [p for p in pauses if p >= a.max_pause]
    natural = [p for p in pauses if p >= 0.30]
    for m in mismatch:
        out.append((-1, "FAIL", "和片段表对不上：" + m))
    out.sort()
    fails = [x for x in out if x[1] == "FAIL" and x[0] not in a.ok]
    print("剪口播关 · %s · %d 段 · 成片 %s · 说话电平 p90 %.1f dB" % (src_name, len(segs), mmss(total / fps), au.p90))
    for f, lv, msg in out:
        tag = "放行" if lv == "FAIL" and f in a.ok else lv
        where = "帧 %6d（%s）" % (f, mmss(f / fps)) if f >= 0 else "全片"
        print("  %-4s %s %s" % (tag, where, msg))
    if not out:
        print("  ✅ 没发现问题")
    print("停顿：≥0.30s 的 %d 处（每分钟 %.1f 处）；≥%.2fs 的 %d 处%s" % (
        len(natural), len(natural) / max(mins, 1e-6), a.max_pause, len(long_p),
        "，最长 %.2fs" % max(pauses) if pauses else ""))
    if a.ok:
        print("放行的帧：%s（理由：%s）" % (sorted(a.ok), a.why))
    print("✅ 过关" if not fails else "❌ %d 处 FAIL 没过关" % len(fails))
    sys.exit(0 if not fails else 1)


# ---------------------------------------------------------------- 字幕

def load_cut(a, W):
    if getattr(a, "timeline", None):
        return segments_from_timeline(a.timeline, W["assetId"], a.fps, getattr(a, "track", None))
    return json.load(open(a.cut, encoding="utf-8"))


def timed_words(W, C):
    """保留下来的每个字在时间线上的起止（秒）。"""
    words = W["words"]
    rate = C.get("rate") or 1.0
    fps = C["fps"]
    out = []
    for (s0, s1), (f0, nf) in zip(C["segments"], C["frames"]):
        t_base = f0 / fps
        for w in words:
            m = (w[0] + w[1]) / 2
            if s0 <= m < s1:
                a = t_base + (max(w[0], s0) - s0) / rate
                b = t_base + (min(w[1], s1) - s0) / rate
                out.append([a, b, w[2], w[3]])
    return out


def join_text(toks):
    s = ""
    for t in toks:
        t = re.sub(r"[，。、！？：；,.!?:;]+$", "", t)
        if s and re.match(r"[A-Za-z0-9]", t[:1]) and re.match(r"[A-Za-z0-9]", s[-1:]):
            s += " "
        s += t
    return s


def cmd_lines(a):
    W = load_words(a.words)
    tw = timed_words(W, load_cut(a, W))
    lines, cur = [], []
    for k, w in enumerate(tw):
        cur.append(w)
        txt = norm("".join(x[2] for x in cur))
        end = w[2][-1:] in SENT_END + COMMA
        nxt_gap = tw[k + 1][0] - w[1] if k + 1 < len(tw) else 9
        if end or nxt_gap > 0.25:
            lines.append(join_text([x[2] for x in cur]))
            cur = []
        elif len(txt) >= a.max:
            # 超长：在后半截里字和字间隙最大的地方断，尽量不把一个词拆开
            half = max(1, len(cur) // 2)
            cut_at = max(range(half, len(cur)), key=lambda j: cur[j][0] - cur[j - 1][1])
            lines.append(join_text([x[2] for x in cur[:cut_at]]))
            cur = cur[cut_at:]
    if cur:
        lines.append(join_text([x[2] for x in cur]))
    open(a.out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("断句草稿 %d 行 → %s（按标点、停顿和 %d 字上限切的，AI 按意思再改）" % (len(lines), a.out, a.max))


def srt_time(t):
    ms = int(round(t * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def cmd_srt(a):
    W = load_words(a.words)
    C = load_cut(a, W)
    tw = timed_words(W, C)
    end_t = (C["frames"][-1][0] + C["frames"][-1][1]) / C["fps"]  # 字幕不能超出画面结尾，否则时间线被撑长、片尾多出黑帧
    # 字流逐字展开
    chars, owner = [], []
    for k, w in enumerate(tw):
        for ch in norm(w[2]):
            chars.append(ch)
            owner.append(k)
    cards, pos = [], 0
    for n, ln in enumerate(open(a.lines, encoding="utf-8"), 1):
        ln = ln.rstrip("\n")
        if not ln.strip():
            continue
        said, show = (ln.split("|", 1) + [None])[:2]
        key = norm(said)
        if not key:
            die("字幕第 %d 行是空的" % n)
        got = "".join(chars[pos:pos + len(key)])
        if got != key:
            ctx = "".join(chars[max(0, pos - 6):pos]) + "【" + "".join(chars[pos:pos + len(key) + 4]) + "】"
            die("字幕第 %d 行「%s」和口播对不上，这里口播是：%s\n  （每行的原话必须按顺序照抄转写；要改上屏文字写成 原话|上屏文字）" % (n, said, ctx))
        k0, k1 = owner[pos], owner[pos + len(key) - 1]
        pos += len(key)
        text = (show if show is not None else said).strip()
        text = re.sub(r"[，。,.]+$", "", text)
        if text:
            cards.append([tw[k0][0], tw[k1][1], text, n])
    if pos < len(chars):
        die("字幕行没覆盖完：后面还剩「%s…」没断（%d 字）" % ("".join(chars[pos:pos + 20]), len(chars) - pos))
    # 卡和卡之间的小空隙（< gap）补满，避免字幕闪；卡尾最多延 0.3 秒
    for k in range(len(cards)):
        nxt = cards[k + 1][0] if k + 1 < len(cards) else None
        if nxt is not None and nxt - cards[k][1] < a.gap:
            cards[k][1] = nxt
        else:
            cards[k][1] = min(cards[k][1] + 0.3, nxt if nxt is not None else cards[k][1] + 0.3)
        cards[k][1] = min(cards[k][1], end_t)
    long_cards = [c for c in cards if len(norm(c[2])) > a.max]
    with open(a.out, "w", encoding="utf-8") as f:
        for k, (s, e, t, _) in enumerate(cards, 1):
            f.write("%d\n%s --> %s\n%s\n\n" % (k, srt_time(s), srt_time(e), t))
    print("SRT %d 张卡 → %s" % (len(cards), a.out))
    if long_cards:
        print("⚠️ %d 张卡超过 %d 字，可能折行：%s" % (len(long_cards), a.max, "；".join("第%d行「%s」" % (c[3], c[2]) for c in long_cards[:10])))


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("words", help="读 ChatCut 转写，出逐字稿")
    p.add_argument("--project", help=".chatcutproject 目录（list_projects 返回的 projectPath）")
    p.add_argument("--asset", help="素材 ID 或前缀（项目里有多份转写时要给）")
    p.add_argument("--transcript", help="直接给转写 JSON 路径（不给 --project 时）")
    p.add_argument("--media", help="原片路径（默认从项目里读）")
    p.add_argument("--out", default="words.json")
    p.set_defaults(func=cmd_words)

    p = sub.add_parser("cut", help="按删除清单 + 能量切片段")
    p.add_argument("--words", default="words.json")
    p.add_argument("--deletions", help="删除清单（一行一条：S012 | 原话或* | 理由）")
    p.add_argument("--media")
    p.add_argument("--out", default="cut.json")
    p.add_argument("--rate", type=float, default=1.0, help="倍速，默认 1.0（保持音调由 ChatCut 处理）")
    p.add_argument("--fps", type=float, default=30, help="时间线帧率，和项目一致")
    p.add_argument("--asset", help="ChatCut 素材 ID（给了就出 edit_item adds）")
    p.add_argument("--track", help="放口播的视频轨 ID")
    p.add_argument("--batch", type=int, default=60, help="adds 每批条数")
    p.add_argument("--min-sil", type=float, default=0.30, help="比这短的静音不动")
    p.add_argument("--pad", type=float, default=0.10, help="全片开头 / 结尾留的静音")
    p.add_argument("--min-pause", type=float, default=0.20, help="句子中间的停顿压到多长")
    p.add_argument("--comma-pause", type=float, default=0.24, help="逗号处停顿")
    p.add_argument("--sent-pause", type=float, default=0.34, help="句末停顿")
    p.add_argument("--para-pause", type=float, default=0.50, help="段落停顿")
    p.add_argument("--para-gap", type=float, default=1.0, help="原片停顿 ≥ 这么长算换段落")
    p.add_argument("--sil", type=float, help="手动静音阈值 dB（默认按电平自动）")
    p.add_argument("--audit", type=float, help="手动刀口阈值 dB")
    p.set_defaults(func=cmd_cut)

    p = sub.add_parser("audit", help="剪口播关")
    p.add_argument("--words", default="words.json")
    p.add_argument("--cut", help="cut 的输出")
    p.add_argument("--timeline", help="ChatCut 时间线 JSON（<projectPath>/timelines/<timelineId>.json），查实际提交的结果")
    p.add_argument("--track", help="时间线上口播音频轨 ID 前缀（默认取片段最多的那条）")
    p.add_argument("--fps", type=float, default=30)
    p.add_argument("--media")
    p.add_argument("--max-pause", type=float, default=0.6, help="成片里超过这么长的停顿要报")
    p.add_argument("--ok", type=lambda s: {int(x) for x in s.split(",") if x.strip()}, default=set(),
                   help="听过、确认没问题的 FAIL 帧号，逗号隔开（必须同时写 --why）")
    p.add_argument("--why", default="")
    p.add_argument("--sil", type=float)
    p.add_argument("--audit", type=float)
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("lines", help="字幕断句草稿")
    p.add_argument("--words", default="words.json")
    p.add_argument("--cut", default="cut.json")
    p.add_argument("--max", type=int, default=14, help="一张卡最多几个字")
    p.add_argument("--out", default="lines.txt")
    p.add_argument("--timeline", help="改用 ChatCut 时间线 JSON 的实际片段（时间线手改过时用）")
    p.add_argument("--track")
    p.add_argument("--fps", type=float, default=30)
    p.set_defaults(func=cmd_lines)

    p = sub.add_parser("srt", help="字幕行 → SRT")
    p.add_argument("--words", default="words.json")
    p.add_argument("--cut", default="cut.json", help="片段表；时间线改过要先 audit --timeline 核对一致")
    p.add_argument("--lines", default="lines.txt")
    p.add_argument("--out", default="captions.srt")
    p.add_argument("--max", type=int, default=16, help="超过这么多字的卡报警")
    p.add_argument("--gap", type=float, default=0.5, help="卡间空隙小于这个就补满")
    p.add_argument("--timeline", help="改用 ChatCut 时间线 JSON 的实际片段（时间线手改过时用）")
    p.add_argument("--track")
    p.add_argument("--fps", type=float, default=30)
    p.set_defaults(func=cmd_srt)

    a = ap.parse_args()
    if a.cmd == "audit" and a.ok and not a.why.strip():
        die("--ok 放行必须写 --why（听过了、为什么没问题）")
    if a.cmd == "words" and not (a.project or a.transcript):
        die("要 --project（.chatcutproject 目录）或 --transcript")
    a.func(a)


if __name__ == "__main__":
    main()
