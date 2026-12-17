import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

# ================= 全局配置区（由 GitHub Actions 环境变量控制） =================
RCLONE_REMOTE = os.getenv("RCLONE_REMOTE", "").strip().rstrip(":")
TARGET_DIR = os.getenv("TARGET_DIR", "").strip("/")
RECURSIVE = os.getenv("RECURSIVE", "true").lower() == "true"

DELETE_ORIGINAL = os.getenv("DELETE_ORIGINAL", "true").lower() == "true"
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"          # True：转换并上传MP4，但不删原TS，且发测试通知
MIN_FILE_AGE_SEC = int(os.getenv("MIN_FILE_AGE_SEC", "300"))       # 仅处理修改时间超过 5 分钟的文件（防碰正在上传的文件）
FFMPEG_TIMEOUT = int(os.getenv("FFMPEG_TIMEOUT", "1800"))          # 单文件单策略超时（秒）
MIN_SIZE_RATIO = float(os.getenv("MIN_SIZE_RATIO", "0.75"))        # 截断校验阈值
MIN_CLEAN_RATIO = float(os.getenv("MIN_CLEAN_RATIO", "0.80"))      # 删原 TS 的最低 MP4/TS 体积比
MAX_RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", "5400"))        # 单次运行软上限 1.5 小时（摊平公开库单次负载）
MAX_FAIL_RETRIES = int(os.getenv("MAX_FAIL_RETRIES", "2"))         # 坏文件最大自动重试次数（防死循环刷屏）

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
# ============================================================================

REMOTE_ROOT = f"{RCLONE_REMOTE}:{TARGET_DIR}" if TARGET_DIR else f"{RCLONE_REMOTE}:"
RCLONE_FLAGS = ["--tpslimit", "4", "--tpslimit-burst", "8"]
FAIL_CACHE_NAME = ".remux_failed_cache.json"
REMOTE_FAIL_CACHE = f"{REMOTE_ROOT}/{FAIL_CACHE_NAME}"


def mask_name(path: str) -> str:
    """将真实路径/文件名转换为固定长度匿名编号，供公开日志输出"""
    return "item_" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]


def run_rclone(args: list[str], timeout: int = 300, retries: int = 3) -> subprocess.CompletedProcess:
    """带限速与指数退避重试的 rclone 调用"""
    cmd = ["rclone", *RCLONE_FLAGS, *args]
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
            )
            if res.returncode == 0:
                return res
            last_err = res.stderr.strip() or f"exit {res.returncode}"
        except subprocess.TimeoutExpired:
            last_err = f"timeout > {timeout}s"
        if attempt < retries:
            time.sleep(3 * attempt)
    raise RuntimeError(f"rclone {args[0]} 失败: {last_err}")


def rclone_lsjson(remote_path: str, recursive: bool = False) -> list[dict]:
    args = ["lsjson", "--files-only", "--hash", "--fast-list"]
    if recursive:
        args.append("--recursive")
    args.append(remote_path)
    res = run_rclone(args, timeout=300, retries=3)
    return json.loads(res.stdout) if res.stdout.strip() else []


def rclone_stat(remote_file: str) -> dict | None:
    cmd = ["rclone", *RCLONE_FLAGS, "lsjson", "--stat", "--hash", remote_file]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return json.loads(res.stdout)
    except Exception:
        return None


def get_md5(item: dict) -> str:
    """兼容不同版本 rclone 的 md5/MD5 键名大小写"""
    for k, v in (item.get("Hashes") or {}).items():
        if k.lower() == "md5" and v:
            return str(v).lower()
    return ""


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_rfc3339(ts_str: str) -> float:
    """安全解析带任意小数秒精度的 RFC3339 时间戳"""
    cleaned = re.sub(r"(\.\d{6})\d+", r"\1", ts_str).replace("Z", "+00:00")
    return datetime.fromisoformat(cleaned).timestamp()


def send_telegram(text: str):
    """零依赖 Telegram 推送，超长消息自动分段发送"""
    if not (TG_BOT_TOKEN and TG_CHAT_ID):
        print("[Telegram] 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过通知。", flush=True)
        return

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    max_len = 3800
    chunks = [text[i : i + max_len] for i in range(0, len(text), max_len)]

    for idx, chunk in enumerate(chunks, 1):
        prefix = f"({idx}/{len(chunks)})\n" if len(chunks) > 1 else ""
        payload = json.dumps({"chat_id": TG_CHAT_ID, "text": prefix + chunk}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status != 200:
                    print(f"[Telegram] 返回异常状态码: {resp.status}", flush=True)
        except urllib.error.HTTPError as e:
            print(f"[Telegram] 发送失败 HTTP {e.code}", flush=True)
        except Exception as e:
            print(f"[Telegram] 发送异常: {type(e).__name__}", flush=True)


def load_fail_cache(work_dir: Path) -> dict:
    local_cache = work_dir / FAIL_CACHE_NAME
    try:
        res = subprocess.run(
            ["rclone", *RCLONE_FLAGS, "copyto", REMOTE_FAIL_CACHE, str(local_cache)],
            capture_output=True, text=True, timeout=60,
        )
        if res.returncode == 0 and local_cache.exists():
            return json.loads(local_cache.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def save_fail_cache(work_dir: Path, cache: dict):
    local_cache = work_dir / FAIL_CACHE_NAME
    try:
        if not cache:
            subprocess.run(
                ["rclone", *RCLONE_FLAGS, "deletefile", "--drive-use-trash=false", REMOTE_FAIL_CACHE],
                capture_output=True, timeout=60,
            )
            return
        local_cache.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        run_rclone(["copyto", str(local_cache), REMOTE_FAIL_CACHE], timeout=60, retries=2)
    except Exception as e:
        print(f"[警告] 保存失败记录缓存时出错 ({type(e).__name__})", flush=True)


def probe_media(path: Path) -> dict:
    """安全探测媒体流信息（过滤 attached_pic 封面假视频流）"""
    info = {"v_codec": None, "a_codec": None, "has_video": False, "has_audio": False, "duration": None}
    cmd = [
        "ffprobe", "-v", "error",
        "-analyzeduration", "50M", "-probesize", "50M",
        "-show_entries", "stream=codec_type,codec_name:stream_disposition=attached_pic:format=duration",
        "-of", "json", str(path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        if res.returncode != 0 or not res.stdout.strip():
            return info
        data = json.loads(res.stdout)
        for s in data.get("streams") or []:
            ctype = s.get("codec_type")
            disp = s.get("disposition") or {}
            if ctype == "video" and not disp.get("attached_pic") and not info["has_video"]:
                info["has_video"] = True
                info["v_codec"] = s.get("codec_name")
            elif ctype == "audio" and not info["has_audio"]:
                info["has_audio"] = True
                info["a_codec"] = s.get("codec_name")
        dur_str = (data.get("format") or {}).get("duration")
        if dur_str is not None and float(dur_str) > 0:
            info["duration"] = float(dur_str)
    except Exception:
        pass
    return info


def build_strategies(input_path: Path, output_path: Path, meta: dict):
    """三段式无损重封装策略：标准兼容 -> 坏包/ADTS修复 -> 极简兜底"""
    hevc_tag = ["-tag:v", "hvc1"] if meta.get("v_codec") == "hevc" else []
    aac_bsf = ["-bsf:a", "aac_adtstoasc"] if meta.get("a_codec") == "aac" else []

    if meta.get("has_video") or meta.get("has_audio"):
        map_s1 = (["-map", "0:v:0"] if meta.get("has_video") else []) + (["-map", "0:a?"] if meta.get("has_audio") else [])
        map_s2 = (["-map", "0:v:0"] if meta.get("has_video") else []) + (["-map", "0:a:0?"] if meta.get("has_audio") else [])
    else:
        map_s1 = ["-map", "0:v:0?", "-map", "0:a?"]
        map_s2 = ["-map", "0:v:0?", "-map", "0:a:0?"]

    base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    return [
        (
            "标准兼容",
            base
            + ["-analyzeduration", "50M", "-probesize", "50M", "-i", str(input_path)]
            + map_s1
            + ["-c", "copy", "-max_muxing_queue_size", "4096", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart"]
            + hevc_tag
            + [str(output_path)],
        ),
        (
            "坏包修复",
            base
            + [
                "-fflags", "+genpts+discardcorrupt",
                "-err_detect", "ignore_err",
                "-analyzeduration", "100M", "-probesize", "100M",
                "-i", str(input_path),
            ]
            + map_s2
            + ["-c", "copy", "-max_muxing_queue_size", "9999", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart"]
            + aac_bsf + hevc_tag + [str(output_path)],
        ),
        (
            "极简兜底",
            base + ["-i", str(input_path), "-c", "copy", "-movflags", "+faststart", str(output_path)],
        ),
    ]


def validate_output(src_size: int, src_meta: dict, out_path: Path):
    if not out_path.exists():
        return False, None, "未生成输出文件"
    out_size = out_path.stat().st_size
    if out_size == 0:
        return False, None, "输出文件为 0 字节"

    out_meta = probe_media(out_path)
    if src_meta.get("has_video") and not out_meta.get("has_video"):
        return False, None, "输出丢失视频流"
    if src_meta.get("has_audio") and not out_meta.get("has_audio"):
        return False, None, "输出丢失音频流"
    if not out_meta.get("has_video") and not out_meta.get("has_audio"):
        return False, None, "输出无法被 ffprobe 识别出有效音视频流"

    size_ratio = out_size / src_size
    if size_ratio < 0.50:
        return False, None, f"输出体积异常过小（占比 {size_ratio:.0%}）"

    src_dur, out_dur = src_meta.get("duration"), out_meta.get("duration")
    warn_msg = None
    if src_dur and out_dur and src_dur > 0:
        if size_ratio < MIN_SIZE_RATIO and out_dur < src_dur * 0.85:
            return False, None, f"疑似截断（体积 {size_ratio:.0%}，时长 {src_dur:.1f}s -> {out_dur:.1f}s）"
        if abs(src_dur - out_dur) > max(15.0, src_dur * 0.05):
            warn_msg = f"时长差异较大（原 {src_dur:.1f}s -> 新 {out_dur:.1f}s，体积比 {size_ratio:.0%}）"

    return True, warn_msg, None


def safe_trash_ts(
    remote_ts: str, expected_snapshot: dict, remote_mp4: str, local_mp4_size: int, local_mp4_md5: str
) -> tuple[bool, str]:
    """删前三重云端校验 + 移入 Drive 回收站（保留30天）"""
    if not DELETE_ORIGINAL:
        return False, "配置为保留原 .ts"

    cloud_mp4 = rclone_stat(remote_mp4)
    if not cloud_mp4:
        return False, "云端未查到目标 .mp4，拒绝删除"

    cloud_mp4_md5 = get_md5(cloud_mp4)
    if cloud_mp4.get("Size") != local_mp4_size or (cloud_mp4_md5 and cloud_mp4_md5 != local_mp4_md5):
        return False, "云端 MP4 大小或 MD5 校验不匹配，拒绝删除"

    ratio = local_mp4_size / expected_snapshot["Size"]
    if ratio < MIN_CLEAN_RATIO:
        return False, f"MP4 体积比 {ratio:.0%} < {MIN_CLEAN_RATIO:.0%}，保留原 .ts"

    # 核对云端原 .ts 与下载前是否为完全相同的同一份文件（防新上传覆盖误删）
    cloud_ts = rclone_stat(remote_ts)
    if not cloud_ts:
        return False, "原 .ts 已不存在"

    snap_md5 = get_md5(expected_snapshot)
    curr_md5 = get_md5(cloud_ts)
    if (
        cloud_ts.get("ID") != expected_snapshot.get("ID")
        or cloud_ts.get("Size") != expected_snapshot.get("Size")
        or (snap_md5 and curr_md5 and snap_md5 != curr_md5)
    ):
        return False, "原 .ts 在转换期间发生变化（疑似新上传），拒绝删除"

    if DRY_RUN:
        return True, f"[演练] 校验全通过，未实际删除（体积比 {ratio:.0%}）"

    run_rclone(["deletefile", "--drive-use-trash=true", remote_ts], timeout=60, retries=3)
    return True, f"已移入 Drive 回收站（释放 {expected_snapshot['Size']/1e6:.1f} MB，体积比 {ratio:.0%}）"


def main():
    if not RCLONE_REMOTE or not TARGET_DIR:
        raise SystemExit("缺少 RCLONE_REMOTE 或 TARGET_DIR 环境变量，已中止以防误扫网盘根目录。")

    t0 = time.time()
    print(f"开始巡检 | RECURSIVE={RECURSIVE} | DELETE={DELETE_ORIGINAL} | DRY_RUN={DRY_RUN}", flush=True)

    work_dir = Path(tempfile.mkdtemp(prefix="gdrive_remux_"))
    retained_list = []   # 转换完成但未删原 .ts（仅推送至 Telegram）
    failed_list = []     # 转换/下载/上传彻底失败（仅推送至 Telegram）
    stats = {"success": 0, "warning": 0, "skipped": 0, "too_new": 0, "failed": 0, "trashed": 0, "muted_fail": 0}

    try:
        all_items = rclone_lsjson(REMOTE_ROOT, recursive=RECURSIVE)
        now_ts = time.time()

        # 1. 清理超过 1 小时的中断残留临时文件
        for item in all_items:
            name = item["Name"]
            if (name.endswith(".remux_part") or name.endswith(".colab_part")) and (
                now_ts - parse_rfc3339(item["ModTime"]) > 3600
            ):
                try:
                    run_rclone(["deletefile", "--drive-use-trash=true", f"{REMOTE_ROOT}/{item['Path']}"], timeout=60, retries=1)
                    print(f"[清理残留] {mask_name(item['Path'])}", flush=True)
                except Exception:
                    pass

        # 读取坏文件重试缓存（仅当云端存在该文件时读取）
        has_cache_file = any(item["Path"] == FAIL_CACHE_NAME for item in all_items)
        fail_cache = load_fail_cache(work_dir) if has_cache_file else {}
        cache_dirty = False

        # 清理缓存中云端已不存在的旧记录
        existing_ids = {item.get("ID") for item in all_items if item.get("ID")}
        stale_keys = [k for k in fail_cache if k not in existing_ids]
        for k in stale_keys:
            del fail_cache[k]
            cache_dirty = True

        existing_mp4 = {
            item["Path"].lower(): item
            for item in all_items
            if item["Name"].lower().endswith(".mp4") and item.get("Size", 0) > 0
        }

        ts_items = []
        seen_dsts = set()
        for item in sorted(all_items, key=lambda x: x["Path"]):
            name = item["Name"]
            if name.startswith("._") or not name.lower().endswith(".ts"):
                continue
            dst_rel = item["Path"][:-3] + ".mp4"
            if dst_rel.lower() in seen_dsts:
                print(f"[跳过冲突] 同目录大小写重名：{mask_name(item['Path'])}", flush=True)
                retained_list.append(f"{item['Path']} | 同目录大小写重名冲突，已跳过并保留")
                continue
            seen_dsts.add(dst_rel.lower())
            ts_items.append(item)

        print(f"扫描到 {len(ts_items)} 个 .ts 文件。\n", flush=True)

        for idx, item in enumerate(ts_items, 1):
            if time.time() - t0 > MAX_RUN_SECONDS:
                print(f"\n达到单次运行软上限（{MAX_RUN_SECONDS}s），优雅退出，剩余文件下轮续传。", flush=True)
                break

            rel_ts = item["Path"]
            tag = mask_name(rel_ts)
            rel_mp4 = rel_ts[:-3] + ".mp4"
            remote_ts = f"{REMOTE_ROOT}/{rel_ts}"
            remote_mp4 = f"{REMOTE_ROOT}/{rel_mp4}"
            file_id = item.get("ID") or rel_ts
            file_sig = f"{item.get('Size')}:{get_md5(item)}"

            # 上传冷却检查：正在上传或刚上传不足 5 分钟的文件跳过
            age_sec = time.time() - parse_rfc3339(item["ModTime"])
            if age_sec < MIN_FILE_AGE_SEC:
                print(f"[{idx}/{len(ts_items)}] 暂跳过（上传冷却中，距修改 {age_sec:.0f}s）：{tag}", flush=True)
                stats["too_new"] += 1
                continue

            # 如果同名 .mp4 已存在则跳过转换
            if rel_mp4.lower() in existing_mp4:
                print(f"[{idx}/{len(ts_items)}] 跳过（云端已存在 .mp4）：{tag}", flush=True)
                stats["skipped"] += 1
                continue

            # 检查是否已达坏文件重试上限（防死循环重试和刷屏）
            rec = fail_cache.get(file_id)
            if rec and rec.get("sig") == file_sig and rec.get("count", 0) >= MAX_FAIL_RETRIES:
                print(f"[{idx}/{len(ts_items)}] 跳过（历史连续失败 {rec['count']} 次，已静默等待人工处理）：{tag}", flush=True)
                stats["muted_fail"] += 1
                continue

            if item.get("Size", 0) <= 0:
                reason = "源文件为 0 字节空文件"
                print(f"[{idx}/{len(ts_items)}] 失败：{tag} | {reason}", flush=True)
                stats["failed"] += 1
                prev = rec["count"] if (rec and rec.get("sig") == file_sig) else 0
                fail_cache[file_id] = {"path": rel_ts, "sig": file_sig, "count": prev + 1, "err": reason}
                cache_dirty = True
                suffix = "（已达重试上限，后续不再提醒）" if prev + 1 >= MAX_FAIL_RETRIES else ""
                failed_list.append(f"{rel_ts} | {reason}{suffix}")
                continue

            job_id = uuid.uuid4().hex[:8]
            local_in = work_dir / f"in_{job_id}.ts"
            local_out = work_dir / f"out_{job_id}.mp4"
            if "/" in rel_mp4:
                mp4_parent, mp4_name = rel_mp4.rsplit("/", 1)
                part_rel = f"{mp4_parent}/.{mp4_name}.{job_id}.remux_part"
            else:
                part_rel = f".{rel_mp4}.{job_id}.remux_part"
            remote_part = f"{REMOTE_ROOT}/{part_rel}"

            try:
                # 1. 拉取到本地临时盘
                run_rclone(["copyto", remote_ts, str(local_in)], timeout=1800, retries=3)
                local_in_size = local_in.stat().st_size
                if local_in_size != item["Size"]:
                    raise RuntimeError(f"下载体积不一致（云端 {item['Size']} vs 本地 {local_in_size}）")

                src_meta = probe_media(local_in)

                # 2. 三段式无损重封装 + 实时完整性校验
                used_strategy, warn_reason, last_err = None, None, "未知 FFmpeg 错误"
                for strat_name, cmd in build_strategies(local_in, local_out, src_meta):
                    if local_out.exists():
                        local_out.unlink()
                    try:
                        res = subprocess.run(
                            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=FFMPEG_TIMEOUT
                        )
                    except subprocess.TimeoutExpired:
                        last_err = f"{strat_name}超时"
                        continue
                    if res.returncode != 0:
                        tail = res.stderr.strip().splitlines()[-1] if res.stderr else f"exit {res.returncode}"
                        last_err = f"{strat_name}: {tail}"
                        continue
                    ok, warn_msg, fail_msg = validate_output(local_in_size, src_meta, local_out)
                    if ok:
                        used_strategy, warn_reason = strat_name, warn_msg
                        break
                    last_err = f"{strat_name}校验未通过: {fail_msg}"

                if local_in.exists():
                    local_in.unlink()

                if not used_strategy:
                    raise RuntimeError(last_err)

                local_out_size = local_out.stat().st_size
                local_out_md5 = md5_file(local_out)

                # 3. 原子上传回 Drive：先传 .remux_part，再原子重命名为 .mp4
                run_rclone(["copyto", str(local_out), remote_part], timeout=1800, retries=3)
                run_rclone(["moveto", remote_part, remote_mp4], timeout=120, retries=3)

                # 若之前有失败记录，本次成功则清除
                if file_id in fail_cache:
                    del fail_cache[file_id]
                    cache_dirty = True

                # 4. 删前核验与安全回收
                if warn_reason:
                    print(f"[{idx}/{len(ts_items)}] 完成[警告保留TS]({used_strategy})：{tag} | {warn_reason}", flush=True)
                    retained_list.append(f"{rel_ts} | {warn_reason}（已生成 MP4，保留原 TS 待抽查）")
                    stats["warning"] += 1
                else:
                    trashed, trash_msg = safe_trash_ts(remote_ts, item, remote_mp4, local_out_size, local_out_md5)
                    if trashed:
                        if not DRY_RUN:
                            stats["trashed"] += 1
                        print(f"[{idx}/{len(ts_items)}] 成功({used_strategy})：{tag} | {trash_msg}", flush=True)
                    else:
                        print(f"[{idx}/{len(ts_items)}] 完成[保留TS]({used_strategy})：{tag} | {trash_msg}", flush=True)
                        if DELETE_ORIGINAL:
                            retained_list.append(f"{rel_ts} | {trash_msg}")
                    stats["success"] += 1

            except Exception as e:
                err_msg = str(e)
                # 公开日志不打印原始报错（防止 rclone 错误信息带出网盘路径），完整错误发到 Telegram
                print(f"[{idx}/{len(ts_items)}] 失败：{tag} | 错误类型={type(e).__name__}（详情见 Telegram）", flush=True)
                stats["failed"] += 1
                prev = rec["count"] if (rec and rec.get("sig") == file_sig) else 0
                new_cnt = prev + 1
                fail_cache[file_id] = {"path": rel_ts, "sig": file_sig, "count": new_cnt, "err": err_msg}
                cache_dirty = True
                suffix = "（已达重试上限，后续不再提醒）" if new_cnt >= MAX_FAIL_RETRIES else ""
                failed_list.append(f"{rel_ts} | {err_msg}{suffix}")
                # 清理可能残留的云端 .remux_part
                subprocess.run(
                    ["rclone", *RCLONE_FLAGS, "deletefile", "--drive-use-trash=true", remote_part],
                    capture_output=True, timeout=60,
                )
            finally:
                for p in (local_in, local_out):
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass

        if cache_dirty:
            save_fail_cache(work_dir, fail_cache)

    except Exception as fatal_err:
        err_text = f"🚨 GDrive 自动转码任务发生严重异常\n目录：{REMOTE_ROOT}\n错误：{fatal_err}"
        print(f"🚨 自动转码任务发生严重异常（{type(fatal_err).__name__}），详细错误已推送 Telegram。", flush=True)
        send_telegram(err_text)
        raise SystemExit(1)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    elapsed = time.time() - t0
    summary = (
        f"耗时 {elapsed:.1f}s | 成功 {stats['success']} | 回收旧TS {stats['trashed']} | "
        f"警告保留 {stats['warning']} | 失败 {stats['failed']} | "
        f"已有MP4跳过 {stats['skipped']} | 冷却跳过 {stats['too_new']}"
    )
    print(f"\n全部结束：{summary}", flush=True)

    # 通知策略（发往私有 Telegram，保留真实目录与文件名）
    if retained_list or failed_list:
        lines = ["⚠️ GDrive TS→MP4 有未删除或失败文件", f"目录：{TARGET_DIR}", f"统计：{summary}"]
        if retained_list:
            lines.append(f"\n🟡 已生成 MP4 但保留原 .ts（{len(retained_list)} 个）：")
            lines.extend(f"- {x}" for x in retained_list)
        if failed_list:
            lines.append(f"\n🔴 转换失败保留原 .ts（{len(failed_list)} 个）：")
            lines.extend(f"- {x}" for x in failed_list)
        send_telegram("\n".join(lines))
    elif DRY_RUN:
        send_telegram(f"✅ GDrive TS→MP4 演练模式完成\n目录：{TARGET_DIR}\n统计：{summary}\n（演练模式未删除任何原 .ts）")
    elif stats["success"] > 0:
        send_telegram(f"✅ GDrive TS→MP4 自动转码完成\n目录：{TARGET_DIR}\n统计：{summary}")
    else:
        send_telegram(f"💤 GDrive TS→MP4 定时巡检完成（无新文件）\n目录：{TARGET_DIR}\n统计：{summary}")


if __name__ == "__main__":
    main()
