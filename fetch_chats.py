"""
fetch_chats.py
YouTubeチャンネルの過去N日間(デフォルト30日)のライブ配信とプレミア公開について、
チャットリプレイ(live_chat.json)をまとめてダウンロードする。

使い方:
    python fetch_chats.py @チャンネルハンドル                     # 初回は過去30日、2回目以降は直近7日を確認
    python fetch_chats.py https://www.youtube.com/@xxxx --days 14
    python fetch_chats.py @xxxx --cookies-from-browser firefox   # メンバー限定配信も取る場合

保存先 (デフォルト):
    data/<チャンネルID>/chats/<動画ID>.live_chat.json
    data/<チャンネルID>/videos.json   ← 配信のメタ情報と取得状況
    (チャンネル名を変えられても同じフォルダに保存されるよう、フォルダ名はチャンネルID)

一度結論が出た配信 (保存済み・チャットなし・メンバー限定など) は次回から飛ばすので、
何度実行しても新しい配信だけを確認する。配信中だった枠や取得に失敗した枠は次回また確認する。
"""

import argparse
import json
import re
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import yt_dlp
except ImportError:
    sys.exit("yt-dlp が入っていません。  pip install -U yt-dlp  を実行してください。")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

JST = timezone(timedelta(hours=9))
FIRST_DAYS = 30   # 初めて取得するチャンネルは、直近30日の集計が埋まるよう30日分を確認する
DAILY_DAYS = 7    # 2回目以降は直近7日を確認する (1日止まっても取りこぼさないように)

# 一度この結論になった枠は次回から確認しない
FINAL_STATUSES = {"ok", "skip_old", "skip_not_stream", "no_chat", "members_only",
                  "became_members_only", "members_only_video"}
# 取得に失敗した枠。確認範囲 (直近7日) から外れても、直近30日の集計に入る間は確認し直す
RETRY_STATUSES = {"error", "chat_failed"}
# GitHub Actions からは、ほぼすべての枠で情報が欠けて返ってくる (配信かどうか・開始時刻がない)。
# チャットがあれば配信と分かるが、チャットがない枠は普通の動画か、チャットリプレイのない配信か決められない。
# 配信直後はアーカイブの処理中でチャットがまだ出ないことがあるので、この日数だけ確認し直してから結論を出す
LIMITED_GIVEUP_DAYS = 3
# 上のように情報が欠けたまま「チャットリプレイなし」と決めたライブタブの枠は、アーカイブの処理が長引いて
# チャットが後から出てくることがあるので、配信から30日の間は週1回 (この曜日。0 = 月曜) だけ確認し直す
RECHECK_WEEKDAY = 0
# チャットの最後の発言が、配信時間のこの割合より前で終わっていたら「途中で切れた」とみなす (正常な枠は 98% 以上)
CHAT_COMPLETE_RATIO = 0.9
# 非公開・削除された枠は、この日数だけ確認し直しても戻らなければ「配信・プレミアではない」扱いで確定する
# (中身が分からず集計にも使えないので、再確認待ちのまま残さない)
UNAVAILABLE_HINTS = ("Private video", "Video unavailable", "This video is unavailable", "video has been removed",
                     "This video is no longer available")

STATUS_LABEL = {
    "ok": "保存",
    "skip_old": "期間外",
    "skip_not_stream": "配信・プレミアではない",
    "no_chat": "チャットリプレイなし (アーカイブ編集・チャット無効の可能性)",
    "members_only": "メンバー限定のため取得不可",
    "became_members_only": "配信後にメンバー限定に変更されたため取得不可",
    "members_only_video": "メンバー限定動画 (配信かどうか不明)",
    "processing": "アーカイブ処理中 (次回また確認)",
    "chat_failed": "チャット取得失敗 (次回また確認)",
    "live_now": "配信中 (次回また確認)",
    "error": "エラー (次回また確認)",
}


# ---------------------------------------------------------------------------
# 引数
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="過去N日間の配信・プレミア公開のチャットリプレイを一括ダウンロード")
    p.add_argument("channel", help="チャンネルのURL / @ハンドル / チャンネルID(UC...)")
    p.add_argument("--days", type=float, default=None,
                   help=f"何日前までの配信を対象にするか (既定: 初回 {FIRST_DAYS} 日、2回目以降 {DAILY_DAYS} 日)")
    p.add_argument("--hours", type=float, default=None, help="何時間前までを対象にするか (指定すると --days より優先)")
    p.add_argument("--out", default=None, help="保存先フォルダ (既定: data/<チャンネルID>)")
    p.add_argument("--max-scan", type=int, default=150,
                   help="各タブを最大何件までさかのぼって調べるか (既定: 150)")
    p.add_argument("--no-premieres", action="store_true", help="動画タブ (プレミア公開) を調べない")
    p.add_argument("--cookies-from-browser", default=None, metavar="BROWSER",
                   help="ブラウザのログイン情報を使う (firefox / chrome / edge など)。メンバー限定配信の取得に必要")
    p.add_argument("--cookies", default=None, metavar="FILE", help="cookies.txt を使う場合のパス")
    p.add_argument("--sleep", type=float, default=2.0, help="配信ごとの待ち時間(秒) (既定: 2)")
    p.add_argument("--recheck-settled", action="store_true",
                   help="情報が欠けたまま「チャットリプレイなし」と決めた枠を、曜日に関係なく今回確認し直す")
    return p.parse_args()


def channel_base_url(s: str) -> str:
    s = s.strip()
    if s.startswith("http"):
        return re.sub(r"/(videos|streams|shorts|featured|live|community|playlists)/?$", "", s.rstrip("/"))
    if s.startswith("@"):
        return f"https://www.youtube.com/{s}"
    if s.startswith("UC") and len(s) == 24:
        return f"https://www.youtube.com/channel/{s}"
    return f"https://www.youtube.com/@{s}"


def safe_dirname(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_") or "channel"


class YtLog:
    """yt-dlp の警告を画面には出さずに集め、YouTube の制限に関係するものだけ最後に表示する"""
    HINTS = ("Sign in to confirm", "not a bot", "HTTP Error 429", "Too Many Requests", "rate-limit")

    def __init__(self):
        self.notable = []
        self.recent = []   # 直近の警告 (fetch_one が1枠ごとに空にして、見られない理由を拾うのに使う)

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        if len(self.recent) < 50:
            self.recent.append(msg.strip())
        if any(h in msg for h in self.HINTS) and len(self.notable) < 20:
            self.notable.append(msg.strip())

    def error(self, msg):
        self.warning(msg)


YTLOG = YtLog()


def base_ydl_opts(args) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": False,
        "logger": YTLOG,
        "noprogress": True,                # 進捗表示でログが埋まらないようにする
        "ignoreerrors": False,
        "ignore_no_formats_error": True,   # 動画本体は落とさないので形式エラーは無視
        "skip_download": True,
        "retries": 5,
        "fragment_retries": 10,
    }
    if args.cookies_from_browser:
        opts["cookiesfrombrowser"] = (args.cookies_from_browser,)
    if args.cookies:
        opts["cookiefile"] = args.cookies
    return opts


def fmt_ts(ts) -> str:
    if not ts:
        return "?"
    return datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d %H:%M")


def parse_jst(s):
    """fmt_ts の形 (2026-10-18 09:03) を UNIX秒に戻す。読めなければ None"""
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=JST).timestamp()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# メンバー限定コンテンツの「どのレベル以上が見られるか」
# ---------------------------------------------------------------------------
LEVEL_RES = [
    re.compile(r"レベル\s*(.+?)\s*以上のメンバー"),
    re.compile(r"members on level:?\s*(.+?)\s*\(or any higher level\)", re.I),
]


def level_from_text(text: str) -> str:
    for rx in LEVEL_RES:
        m = rx.search(text or "")
        if m:
            return m.group(1).strip()
    return ""


def members_only_level(video_id: str) -> str:
    """ログインなしで視聴ページを開き、「この動画は、このチャンネルのレベル level2 以上のメンバーが対象です」から
    レベル名を取り出す。取れなければ空文字 (レベルが1種類しかないチャンネルはレベル名が出ないこともある)"""
    req = urllib.request.Request(
        f"https://www.youtube.com/watch?v={video_id}&hl=ja&gl=JP",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36",
                 "Accept-Language": "ja-JP"})
    try:
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    except Exception:
        return ""
    m = re.search(r'"playabilityStatus":\{"status":"[A-Z_]+","reason":"([^"]+)"', html)
    return level_from_text(m.group(1) if m else html)


# ---------------------------------------------------------------------------
# 1. ライブタブ・動画タブから候補を列挙 (おおよその日付で粗く絞る)
# ---------------------------------------------------------------------------
def list_tab(args, url: str, rough_cutoff: float):
    opts = base_ydl_opts(args)
    opts.update({
        "extract_flat": "in_playlist",
        "playlistend": args.max_scan,
        # 「3日前」などの表記からおおよその日時を計算させる
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
    })
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as e:
            if "does not have a" in str(e):   # 動画タブ・ライブタブがないチャンネル
                return None, []
            raise
    entries = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        ts = e.get("timestamp")
        if ts is not None and ts < rough_cutoff:
            break  # タブは新しい順なので、ここから先は全部古い
        entries.append(e)
    return info, entries


def rough_margin(cutoff_ts: float) -> float:
    # 「1か月前」「2日前」などは粒度が粗いので、余裕を持たせて取りこぼしを防ぐ
    return 14 * 86400 if (time.time() - cutoff_ts) > 8 * 86400 else 2 * 86400


def list_candidates(args, cutoff_ts: float):
    base = channel_base_url(args.channel)
    rough_cutoff = cutoff_ts - rough_margin(cutoff_ts)
    tabs = [("live", base + "/streams")]
    if not args.no_premieres:
        tabs.append(("video", base + "/videos"))

    info0, candidates, live_now, seen = None, [], [], set()
    for kind, url in tabs:
        print(f"[1/2] 一覧を取得中: {url}")
        info, entries = list_tab(args, url, rough_cutoff)
        info0 = info0 or info
        for e in entries:
            if e["id"] in seen:
                continue
            seen.add(e["id"])
            status = e.get("live_status")
            item = {"id": e["id"], "title": e.get("title"), "approx_ts": e.get("timestamp"), "tab": kind,
                    "members_only": e.get("availability") == "subscriber_only"}
            if status == "is_live":
                live_now.append(item)   # 配信中は取らない。公開状態だけ記録して次回確認する
            elif status != "is_upcoming":
                candidates.append(item)
    if info0 is None:
        sys.exit("チャンネルが見つかりません。")
    channel = {
        "channel": info0.get("channel") or info0.get("uploader") or info0.get("title") or "channel",
        "channel_id": info0.get("channel_id") or info0.get("id"),
        "handle": info0.get("uploader_id") or "",              # 例: @LainPaterson
        "subscribers": info0.get("channel_follower_count"),    # 登録者数 (取得時点・概数)
    }
    return channel, candidates, live_now


# ---------------------------------------------------------------------------
# 2. 各枠を詳しく調べ、期間内の配信・プレミア公開ならチャットを保存
# ---------------------------------------------------------------------------
def fetch_one(args, video_id: str, chats_dir: Path, cutoff_ts: float, prev: dict, tab: str = "live"):
    opts = base_ydl_opts(args)
    opts.update({
        "writesubtitles": True,
        "subtitleslangs": ["live_chat"],
        "outtmpl": {"default": str(chats_dir / "%(id)s.%(ext)s")},
    })
    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(opts) as ydl:
        YTLOG.recent.clear()
        info = ydl.extract_info(url, download=False)
        if not info.get("channel_id") and not info.get("formats") and info.get("title") == f"youtube video #{video_id}":
            # 非公開・削除などで見られない枠は、ignore_no_formats_error のせいでエラーにならず、理由 (例: Private video) は
            # 警告に出るだけで、中身が空の情報 (タイトルが「youtube video #ID」) が返ってくる。
            # そのままだと「情報が欠けた枠」と区別できないので、理由つきのエラーにして main() の判定に回す
            # yt-dlp 2026.12 から、本当の理由より先に「サインインを求められている」という一般的な警告が出るので、
            # 非公開・削除・メンバー限定と分かる警告を優先し、なければ最初の警告を使う
            warns = [w for w in YTLOG.recent if w.startswith("[youtube]")]
            reason = next((w for w in warns if any(h in w for h in UNAVAILABLE_HINTS) or "members" in w.lower()),
                          warns[0] if warns else None)
            raise yt_dlp.utils.DownloadError(f"ERROR: {reason or 'Video unavailable (中身が空の情報が返ってきた)'}")
        start_ts = info.get("release_timestamp") or info.get("timestamp")
        if not start_ts and info.get("upload_date"):
            start_ts = datetime.strptime(info["upload_date"], "%Y%m%d").replace(tzinfo=JST).timestamp()

        live_status = info.get("live_status")
        has_chat = "live_chat" in (info.get("subtitles") or {})
        members_only = info.get("availability") == "subscriber_only"
        # YouTube に制限されると (GitHub Actions などデータセンターからのアクセスで起きやすい)、
        # 配信かどうか (live_status) や開始時刻が欠けた情報が返ってくることがある
        limited = live_status is None and not info.get("release_timestamp")
        if live_status in ("was_live", "post_live", "is_live"):
            kind = "live"
        elif has_chat and info.get("release_timestamp"):
            kind = "premiere"     # プレミア公開は not_live だがチャットリプレイがある
        elif has_chat:
            # チャットリプレイがあるのは配信かプレミア公開だけ。情報が欠けていても配信として扱う
            kind = "premiere" if tab == "video" else "live"
        else:
            kind = "video"
        meta = {
            "id": video_id,
            "title": info.get("title"),
            "kind": kind,
            "start_ts": start_ts,
            "start_jst": fmt_ts(start_ts),
            "duration_sec": info.get("duration"),
            "view_count": info.get("view_count"),
            "like_count": info.get("like_count"),
            "live_status": live_status,
            "members_only": members_only,
            "has_chat": has_chat,
            "checked_at": fmt_ts(time.time()),
        }
        if limited:
            meta["info_limited"] = True   # 開始時刻は日付だけ (YouTube から欠けた情報が返ってきた)
        if prev.get("seen_live_at"):
            meta["seen_live_at"] = prev["seen_live_at"]
            meta["was_public_when_live"] = prev.get("was_public_when_live")
        if start_ts and start_ts < cutoff_ts:
            return meta, "skip_old"
        if live_status == "is_live":
            return meta, "live_now"
        if members_only and not has_chat:
            meta["members_level"] = members_only_level(video_id)
            if kind == "video":
                return meta, "members_only_video"
            if prev.get("was_public_when_live"):
                return meta, "became_members_only"
            return meta, "members_only"
        if kind == "video" and limited:
            # 配信・プレミア公開かどうか分からない = 情報が欠けている。決めつけずに次回また確認する
            # (動画タブの枠も、情報が欠けているとプレミア公開のチャットを見落とすので同じ扱いにする)
            since = prev.get("failed_since_ts")
            if since and time.time() - since >= LIMITED_GIVEUP_DAYS * 86400:
                # 何日たってもチャットが出てこない → ライブタブの枠は「チャットリプレイなし」の配信、
                # 動画タブの枠は普通の動画と判断する (情報が欠けたまま決めたことを残しておく)
                meta["settled_while_limited"] = True
                if tab == "live":
                    meta["kind"] = "live"
                    # 決めた日の予備の実行 (月曜) で、すぐに確認し直さないようにする
                    meta["rechecked_ts"] = time.time()
                    return meta, "no_chat"
                return meta, "skip_not_stream"
            meta["error"] = "YouTube から配信の情報を取得できませんでした (アクセスを制限されている可能性)"
            meta["tab"] = tab   # 確認範囲から外れて一覧に出なくなっても、どちらのタブの枠か分かるように
            return meta, "error"
        if kind == "video":
            return meta, "skip_not_stream"
        if not has_chat:
            # 配信直後はアーカイブの処理が終わっておらずチャットがまだないことがある
            return meta, "processing" if live_status == "post_live" else "no_chat"

        ydl.process_ie_result(info, download=True)  # live_chat.json を書き出す
    # yt-dlp はチャットの取得失敗をエラーにせず警告だけで済ませることがあるので、ファイルの有無で確認する
    chat_file = chats_dir / f"{video_id}.live_chat.json"
    if not chat_file.exists() or chat_file.stat().st_size == 0:
        return meta, "chat_failed"
    # yt-dlp は途中の応答に続きがないと、そこを終わりとみなして正常終了する (途中までのチャットが成功扱いになる)。
    # 最後の発言の位置が配信時間に届いていなければ取り直す。本当に途中でチャットが止まった配信もあるので、
    # LIMITED_GIVEUP_DAYS 取り直しても変わらなければ、印をつけて今あるチャットを使う
    expected, last = meta.get("duration_sec"), chat_last_offset(chat_file)
    if expected and last is not None and last < expected * CHAT_COMPLETE_RATIO:
        since = prev.get("failed_since_ts")
        if since and time.time() - since >= LIMITED_GIVEUP_DAYS * 86400:
            meta["chat_incomplete"] = True
        else:
            chat_file.unlink(missing_ok=True)
            meta["error"] = f"チャットが途中までしか取れませんでした ({last} / {expected} 秒)"
            return meta, "chat_failed"
    if limited:
        # 開始時刻が日付だけ・配信時間がない → チャットから正確な値を求める
        start, dur = chat_timing(chat_file)
        if start:
            meta["start_ts"], meta["start_jst"] = start, fmt_ts(start)
            meta["start_from_chat"] = True
        if dur and not meta.get("duration_sec"):
            meta["duration_sec"] = dur
    return meta, "ok"


def chat_last_offset(chat_file: Path):
    """チャットの最後の発言が配信の何秒目かを返す (読めなければ None)。ファイルの末尾だけを読む"""
    try:
        with chat_file.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    offsets = re.findall(r'"videoOffsetTimeMsec":\s*"(\d+)"', tail)
    return int(offsets[-1]) // 1000 if offsets else None


def chat_timing(chat_file: Path):
    """チャットリプレイから、配信の開始時刻 (UNIX秒) と長さ (秒) を求める。
    各メッセージには「投稿された時刻 (timestampUsec)」と「配信の何ミリ秒目か (videoOffsetTimeMsec)」が
    両方入っているので、その差が配信の開始時刻になる。YouTube から欠けた情報が返ってきたときに使う。
    求められなければ (None, None)"""
    starts, max_off = [], 0
    try:
        with chat_file.open(encoding="utf-8") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                rep = obj.get("replayChatItemAction", {})
                off = int(rep.get("videoOffsetTimeMsec") or obj.get("videoOffsetTimeMsec") or 0)
                max_off = max(max_off, off)
                if off <= 0 or len(starts) >= 200:
                    continue   # 配信前の待機中のメッセージ (0) は開始時刻の計算に使わない
                for act in rep.get("actions", []):
                    item = (act.get("addChatItemAction") or {}).get("item") or {}
                    for r in item.values():
                        ts = r.get("timestampUsec")
                        if ts:
                            starts.append(int(ts) / 1e6 - off / 1000)
    except OSError:
        return None, None
    if not starts:
        return None, None
    starts.sort()
    return starts[len(starts) // 2], round(max_off / 1000) or None   # 中央値 (ずれた値に引っぱられないように)


def recorded_ids(out_dir: Path) -> set:
    """records に変換済みの動画ID (元のチャットファイルは24時間で消えるので、こちらで「取得済み」を判定する)"""
    rec_dir = out_dir / "records"
    ids = {p.stem for p in rec_dir.glob("*.json")} if rec_dir.exists() else set()
    for pp in rec_dir.glob("*.jsonl") if rec_dir.exists() else []:
        with pp.open(encoding="utf-8") as f:
            ids.update(json.loads(line)["video_id"] for line in f if line.strip())
    return ids


class PartFileLocked(Exception):
    pass


def remove_parts(chats_dir: Path, vid: str) -> bool:
    """途中ファイル (.part) を消す。消せなかったら False"""
    ok = True
    for part in chats_dir.glob(f"{vid}.live_chat.json.part*"):
        try:
            part.unlink(missing_ok=True)
        except OSError:
            ok = False
    return ok


MEMBERS_ONLY_STATUSES = {"members_only", "became_members_only", "members_only_video"}
LIKES_REFRESH_DAYS = 35   # メンバー限定コンテンツの高評価数を取り直す期間 (直近30日の集計に使うため)


def refresh_members_only(args, store: dict, now: float) -> int:
    """直近のメンバー限定コンテンツの高評価数・再生数を取り直す (高評価数は公開後も増えていくため)。
    高評価数は「そのレベル以上のメンバーが少なくともこれだけいる」という推定の手がかりに使う。"""
    n = 0
    for vid, v in store["videos"].items():
        if v.get("status") not in MEMBERS_ONLY_STATUSES or not v.get("start_ts"):
            continue
        if v["start_ts"] < now - LIKES_REFRESH_DAYS * 86400:
            continue
        last = v.get("likes_checked_ts") or 0
        if last and fmt_ts(last)[:10] == fmt_ts(now)[:10]:   # 1日1回 (その日最初の取得) で十分
            continue
        try:
            with yt_dlp.YoutubeDL(base_ydl_opts(args)) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        except Exception:
            continue   # メンバー限定動画はログインなしでは情報が取れないことがある
        if isinstance(info.get("like_count"), int):
            v["like_count"] = info["like_count"]
        if isinstance(info.get("view_count"), int):
            v["view_count"] = info["view_count"]
        v["likes_checked_ts"] = now
        v["likes_checked_at"] = fmt_ts(now)
        n += 1
        time.sleep(args.sleep)
    return n


def is_settled(vid: str, prev: dict, chat_file: Path, cutoff_ts: float, recorded: set) -> bool:
    """前回までに結論が出ていて、もう確認しなくてよい枠か"""
    st = prev.get("status")
    if vid in recorded or (chat_file.exists() and st == "ok"):
        return True   # チャットを取得済み (records に変換済み、または元ファイルがある)
    if st not in FINAL_STATUSES:
        return False
    if st == "ok":
        return False  # 「保存」なのに records も元ファイルもない → 取り直す
    if st == "skip_old":
        # 対象期間を広げて実行したときは、前回「期間外」だった枠も見直す
        return not (prev.get("start_ts") and prev["start_ts"] >= cutoff_ts)
    if st == "no_chat" and prev.get("members_only"):
        return False   # 旧版で「チャットなし」と記録したメンバー限定配信は、レベルを調べ直す
    return True


def main():
    args = parse_args()
    now = time.time()
    # 一覧は長めの範囲で取り、保存先 (= 初回かどうか) がわかってから対象期間を決める
    if args.hours:
        span = args.hours * 3600
    elif args.days:
        span = args.days * 86400
    else:
        span = None
    try:
        channel, candidates, live_now = list_candidates(args, now - (span or FIRST_DAYS * 86400))
    except yt_dlp.utils.DownloadError as e:
        # 一覧すら取れないときは、YouTube にアクセスを止められている可能性が高い。
        # videos.json には何も書かずに終わる (サイトの数値は前回のまま残る)
        print(f"一覧を取得できませんでした: {str(e).splitlines()[0][:200]}")
        print("※「Sign in to confirm you're not a bot」などなら、YouTube にアクセスを制限されています。時間をおいて再実行してください。")
        sys.exit(2)
    out_dir = Path(args.out) if args.out else Path("data") / safe_dirname(channel["channel_id"])
    meta_path = out_dir / "videos.json"
    store = {"videos": {}}
    if meta_path.exists():
        store = json.loads(meta_path.read_text(encoding="utf-8"))
        store.setdefault("videos", {})
    if span is None:
        # 初回の30日分の取得を最後までやり終えていなければ (途中で止まった場合も) 30日分、終えていれば7日分
        span = (DAILY_DAYS if store.get("initial_fetch_done") else FIRST_DAYS) * 86400
    cutoff_ts = now - span
    retry_cutoff = now - FIRST_DAYS * 86400
    # 取りこぼしの確認用: 一覧に出ている直近30日の枠 (終わったもの)。最後に、すべて記録されたかを確かめる
    listed_recent = [c for c in candidates
                     if c["approx_ts"] is None or c["approx_ts"] >= retry_cutoff - rough_margin(retry_cutoff)]
    # 一覧は直近30日分を取っている。確認範囲 (直近7日) より前でも、一度も記録していない枠は調べる
    # (あとから一覧に加わった枠。例: 限定公開だったメンバー限定配信のアーカイブが公開された)
    kept = []
    for c in candidates:
        if c["approx_ts"] is None or c["approx_ts"] >= cutoff_ts - rough_margin(cutoff_ts):
            kept.append(c)
        elif c["id"] not in store["videos"] and c["approx_ts"] >= retry_cutoff - rough_margin(retry_cutoff):
            kept.append({**c, "cutoff_ts": retry_cutoff})
    candidates = kept
    # 確認範囲より前の枠で、取得に失敗したままのもの (初回の30日分の取得中に失敗した枠など) は一覧から外れていて、
    # このままでは二度と確認されない。直近30日の集計に入る間は、ここで候補に加えて確認し直す
    # (配信日が分からない枠は、最初に失敗してから30日間)
    # 「配信中」「アーカイブ処理中」のまま一覧から消えた枠 (配信後に非公開にされたなど) も同じように確認し直す
    listed = {c["id"] for c in candidates} | {c["id"] for c in live_now}
    for vid, v in store["videos"].items():
        if vid in listed or v.get("status") not in RETRY_STATUSES | {"processing", "live_now"}:
            continue
        since = v.get("start_ts") or v.get("failed_since_ts") or parse_jst(v.get("seen_live_at"))
        if since and since < retry_cutoff:
            continue
        candidates.append({"id": vid, "title": v.get("title"), "approx_ts": v.get("start_ts"),
                           "tab": v.get("tab") or ("video" if v.get("kind") == "premiere" else "live"),
                           "members_only": bool(v.get("members_only")), "cutoff_ts": retry_cutoff})
    # 情報が欠けたまま「チャットリプレイなし」と決めたライブタブの枠を、週1回だけ確認し直す
    if args.recheck_settled or datetime.now(JST).weekday() == RECHECK_WEEKDAY:
        by_id = {c["id"]: c for c in candidates}
        for vid, v in store["videos"].items():
            if (v.get("status") != "no_chat" or not v.get("settled_while_limited")
                    or v.get("kind") != "live" or not v.get("start_ts") or v["start_ts"] < retry_cutoff):
                continue
            if not args.recheck_settled and now - (v.get("rechecked_ts") or 0) < 20 * 3600:
                continue   # 同じ日の2回目の実行 (予備の実行) では確認しない
            if vid in by_id:
                by_id[vid].update({"recheck": True, "tab": "live", "cutoff_ts": retry_cutoff})
            else:
                candidates.append({"id": vid, "title": v.get("title"), "approx_ts": v["start_ts"], "tab": "live",
                                   "members_only": bool(v.get("members_only")), "cutoff_ts": retry_cutoff,
                                   "recheck": True})
    chats_dir = out_dir / "chats"
    chats_dir.mkdir(parents=True, exist_ok=True)

    for k in ("subscribers", "handle"):   # YouTube が登録者数などを返さなかった日は、前回の値を残す
        if not channel.get(k) and store.get(k):
            channel[k] = store[k]
    store.update(channel)
    store["fetched_at"] = fmt_ts(now)
    store["fetched_at_ts"] = now
    store["checked_from"] = fmt_ts(cutoff_ts)

    def save():
        meta_path.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")

    # 配信中の枠は取らずに、その時点で公開だったかどうかだけ記録する (配信後のメンバー限定化を見分けるため)
    for c in live_now:
        v = store["videos"].setdefault(c["id"], {"id": c["id"], "title": c["title"], "status": "live_now"})
        v.setdefault("seen_live_at", fmt_ts(now))
        v.setdefault("was_public_when_live", not c["members_only"])
        print(f"  配信中のため今回は取得しません: {c['id']} {(c['title'] or '')[:40]}")

    print(f"  チャンネル: {channel['channel']}  /  候補 {len(candidates)} 件 (対象: {fmt_ts(cutoff_ts)} 以降)")
    print(f"[2/2] チャットリプレイを取得中 → {chats_dir}")

    counts = {"ok": 0, "cached": 0, "skip": 0, "retry": 0}
    recorded = recorded_ids(out_dir)
    for i, c in enumerate(candidates, 1):
        vid = c["id"]
        head = f"  ({i}/{len(candidates)}) {vid} {(c['title'] or '')[:40]}"
        prev = store["videos"].get(vid) or {}
        chat_file = chats_dir / f"{vid}.live_chat.json"
        recheck = c.get("recheck") and vid not in recorded
        if not recheck and is_settled(vid, prev, chat_file, cutoff_ts, recorded):
            counts["cached"] += 1
            continue   # 結論が出ている枠は確認しない (ログも出さない)

        def keep_settled(note):
            # 確認し直しても結論が変わらない (まだチャットがない・見られない) → 前回の結論のまま、確認した日時だけ残す
            store["videos"][vid] = {**prev, "rechecked_ts": now, "rechecked_at": fmt_ts(now)}
            print(f"{head}  … 確認し直しました ({note}。チャットリプレイなしのまま)")
            counts["cached"] += 1
            save()

        try:
            for attempt in range(3):
                # 前回の中断で残った途中ファイルがあると壊れたまま再開されることがあるので消す。
                # Windows では、失敗した直後の途中ファイルを yt-dlp がまだ開いていて消せないことがある。
                # その場合はこの枠を「次回また確認」にして先へ進む (次回は別のプロセスなので消せる)
                if not remove_parts(chats_dir, vid):
                    raise PartFileLocked()
                meta, status = fetch_one(args, vid, chats_dir, c.get("cutoff_ts", cutoff_ts), prev, c["tab"])
                if status != "chat_failed":
                    break
                if attempt < 2:
                    print(f"{head}  … チャット取得に失敗、再試行します ({attempt + 1}/2)")
                    time.sleep(args.sleep * 3)
        except PartFileLocked:
            print(f"{head}  … 途中ファイルが使用中のため、次回また取得します")
            store["videos"][vid] = {**prev, "id": vid, "title": c["title"], "status": "chat_failed",
                                    "error": "途中ファイルが使用中で削除できなかった",
                                    "failed_since_ts": prev.get("failed_since_ts") or now}
            counts["retry"] += 1
            save()
            continue
        except Exception as e:   # 1枠の想定外のエラーで、チャンネル全体を止めない
            if recheck:
                keep_settled(f"見られません: {str(e).splitlines()[0][:80]}")
                continue
            if not isinstance(e, yt_dlp.utils.DownloadError):
                # どこで起きたか (yt-dlp の中かどうか) が後から分かるよう、最後の場所を添える
                tb = traceback.extract_tb(e.__traceback__)[-1]
                msg = f"{type(e).__name__}: {e} (場所: {Path(tb.filename).name}:{tb.lineno})"
                print(f"{head}  … 想定外のエラー (次回また確認): {msg[:150]}")
                store["videos"][vid] = {**prev, "id": vid, "title": c["title"], "status": "error", "error": msg[:300],
                                        "failed_since_ts": prev.get("failed_since_ts") or now}
                counts["retry"] += 1
                save()
                continue
            msg = str(e).splitlines()[0]
            level = level_from_text(msg)
            if level or "members" in msg.lower():
                status = "members_only_video" if c["tab"] == "video" else "members_only"
                meta = {"id": vid, "title": c["title"], "kind": c["tab"], "members_only": True,
                        "members_level": level or members_only_level(vid), "start_ts": c["approx_ts"],
                        "start_jst": fmt_ts(c["approx_ts"]), "checked_at": fmt_ts(time.time())}
            elif any(h in msg for h in UNAVAILABLE_HINTS):
                # 非公開・削除。しばらく戻らなければ確定する (取得の失敗ではないので「失敗」としては数えない)
                since = prev.get("failed_since_ts") or now
                if now - since >= LIMITED_GIVEUP_DAYS * 86400:
                    status = "skip_not_stream"
                    meta = {**prev, "id": vid, "title": c["title"], "unavailable": True,
                            "note": f"非公開・削除 ({datetime.now(JST):%Y-%m-%d} に確認)", "checked_at": fmt_ts(now)}
                    meta.pop("error", None)
                    meta.pop("failed_since_ts", None)
                else:
                    print(f"{head}  … 非公開・削除のため見られません (次回また確認): {msg[:80]}")
                    store["videos"][vid] = {**prev, "id": vid, "title": c["title"], "status": "error",
                                            "error": msg[:300], "unavailable": True, "failed_since_ts": since}
                    counts["retry"] += 1
                    save()
                    continue
            else:
                print(f"{head}  … 失敗: {msg[:120]}")
                store["videos"][vid] = {**prev, "id": vid, "title": c["title"], "status": "error", "error": msg[:300],
                                        "failed_since_ts": prev.get("failed_since_ts") or now}
                counts["retry"] += 1
                save()
                continue

        if recheck and status in RETRY_STATUSES:
            keep_settled("情報が欠けていて、まだチャットが見つかりません")
            continue
        meta["status"] = status
        if status in RETRY_STATUSES:
            meta["failed_since_ts"] = prev.get("failed_since_ts") or now
        if recheck:
            meta["rechecked_ts"], meta["rechecked_at"] = now, fmt_ts(now)
        store["videos"][vid] = meta
        label = STATUS_LABEL[status]
        if status in ("members_only", "became_members_only", "members_only_video") and meta.get("members_level"):
            label += f" [{meta['members_level']} 以上]"
        if c["tab"] == "video" and status == "skip_not_stream":
            counts["skip"] += 1   # 動画タブの普通の動画はログを出さない
        else:
            kind = {"premiere": "プレミア", "live": "配信"}.get(meta.get("kind"), "")
            print(f"{head}  [{meta.get('start_jst', '?')}] {kind} … {label}")
            if status == "ok":
                counts["ok"] += 1
            elif status in FINAL_STATUSES:
                counts["skip"] += 1
            else:
                counts["retry"] += 1
        save()
        time.sleep(args.sleep)

    # 取りこぼしの確認: 一覧に出ている直近30日の枠は、上の処理ですべて記録されているはず
    missing = [c for c in listed_recent if c["id"] not in store["videos"]]
    if missing:
        print(f"⚠ 取りこぼし: 一覧にあるのに記録されていない枠が {len(missing)} 件 ("
              + ", ".join(c["id"] for c in missing[:5]) + ")")
    if YTLOG.notable:
        print(f"⚠ YouTube の制限に関する警告が {len(YTLOG.notable)} 件ありました (例: {YTLOG.notable[0][:160]})")
    limited_n = sum(1 for v in store["videos"].values() if v.get("info_limited") and v.get("checked_at", "") >= fmt_ts(now))
    if limited_n:
        print(f"⚠ {limited_n} 枠で、YouTube から欠けた情報が返ってきました (配信の開始時刻は日付だけになります)")
    refreshed = refresh_members_only(args, store, now)
    if refreshed:
        print(f"  メンバー限定コンテンツ {refreshed} 本の高評価数を更新しました")
    if span >= FIRST_DAYS * 86400 - 60:
        store["initial_fetch_done"] = True   # 30日分を最後まで確認できた
    save()
    print(f"\n完了: 新規 {counts['ok']} / 確認済みで省略 {counts['cached']} / 対象外 {counts['skip']} / 次回再確認 {counts['retry']}")
    print(f"次は集計:  python analyze_badges.py \"{out_dir}\"")


if __name__ == "__main__":
    main()
