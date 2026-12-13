import os
import json
import sys
import time
import requests
import jpholiday
from datetime import date, datetime, timedelta, timezone

ANNOUNCEMENTS_FILE = "announcements.json"
NO_POST_FILE = "no_post_dates.json"
VIDEO_EXTENSIONS = (".mp4", ".mov")
# 予備実行（GitHub schedule）がこの時刻（JST）以降に始まったら投稿しない
SCHEDULE_CUTOFF_HOUR_JST = 12


def load_no_post_dates():
    """投稿そのものを停止する休業日（お盆休み等）のリストを返す。

    休診の告知（announcements.json＝告知を投稿する）とは異なり、
    ここに含まれる日付は一切投稿しない（スキップして正常終了する）。
    """
    if not os.path.exists(NO_POST_FILE):
        return []
    with open(NO_POST_FILE, "r") as f:
        data = json.load(f)
    return [date.fromisoformat(d) for d in data.get("no_post", [])]


def media_type_of(filename):
    """拡張子から Instagram のメディア種別を判定する。"""
    return "VIDEO" if filename.lower().endswith(VIDEO_EXTENSIONS) else "IMAGE"


def load_announcements_for(target_date):
    """target_date が start〜end 範囲内の announcement を返す（両端含む）

    各エントリは以下のキーに正規化して返す。
      media : 投稿するファイル名。画像(.png/.jpg)でも動画(.mp4/.mov)でもよい
      mode  : "add"     … 曜日画像の【あとに】追加で投稿する（既定）
              "replace" … 曜日画像を【出さずに】これを投稿する
    旧形式（"video" キー・mode なし）もそのまま読める。
    """
    if not os.path.exists(ANNOUNCEMENTS_FILE):
        return []
    with open(ANNOUNCEMENTS_FILE, "r") as f:
        data = json.load(f)
    result = []
    for ann in data.get("announcements", []):
        start = date.fromisoformat(ann["start"])
        end = date.fromisoformat(ann["end"])
        if not (start <= target_date <= end):
            continue
        media = ann.get("media") or ann.get("video")
        if not media:
            print(f"[WARN] media/video が指定されていないため無視します: {ann.get('label', ann)}",
                  file=sys.stderr)
            continue
        mode = ann.get("mode", "add")
        if mode not in ("add", "replace"):
            print(f"[WARN] 不明な mode='{mode}' のため add として扱います: {ann.get('label', media)}",
                  file=sys.stderr)
            mode = "add"
        entry = dict(ann)
        entry["media"] = media
        entry["mode"] = mode
        result.append(entry)
    return result


def get_today_image(today):
    if jpholiday.is_holiday(today):
        return "holiday.png"
    day_map = {
        0: "monday.png",
        1: "tuesday.png",
        2: "wednesday.png",
        3: "thursday.png",
        4: "friday.png",
        5: "saturday.png",
        6: "sunday.png",
    }
    return day_map[today.weekday()]


def build_plan(today, announcements):
    """その日の投稿予定を組み立てて [(media_type, filename), ...] を返す。

      - mode="replace" の告知がある日 … 曜日画像を出さず、指定ファイルを投稿
      - それ以外 … 曜日/祝日画像
    mode="add" の告知は、どちらの場合も最後に追加される。

    終日休診の告知も、当日を replace・予告日を add で表現する
    （かつて closures.json という専用の仕組みがあったが、
      休診日ごとに別の動画を指定できない等の制約があったため廃止した）。
    """
    plan = []
    replacements = [a for a in announcements if a["mode"] == "replace"]
    additions = [a for a in announcements if a["mode"] == "add"]

    if replacements:
        for ann in replacements:
            plan.append((media_type_of(ann["media"]), ann["media"]))
    else:
        plan.append(("IMAGE", get_today_image(today)))

    for ann in additions:
        plan.append((media_type_of(ann["media"]), ann["media"]))
    return plan


def raise_for_status_with_body(response):
    """raise_for_status と同様だが、エラー時にレスポンス本文も表示する。"""
    if not response.ok:
        print(f"[ERROR] HTTP {response.status_code}: {response.text}", file=sys.stderr)
        response.raise_for_status()


# status_code が FINISHED でも、直後の media_publish が
# 「Media ID is not available / not ready for publishing」(subcode 2207027) で
# 弾かれることがあるため、その場合は少し待って再試行する。
PUBLISH_NOT_READY_SUBCODE = 2207027
PUBLISH_MAX_ATTEMPTS = 6
PUBLISH_RETRY_WAIT = 10

# FINISHED 直後の media_publish が「Media Not Found」(subcode 2207006) で
# 弾かれることがある（作成したコンテナが Instagram 側で失われる一時的な障害）。
# この場合は同じ creation_id では回復しないため、コンテナを作り直して再試行する。
# is_transient=true のエラーも同様に作り直しで再試行する。
RECREATE_SUBCODES = {2207006}
POST_MAX_ATTEMPTS = 3
POST_RETRY_WAIT = 30


class RecreateContainer(Exception):
    """コンテナを作り直せば成功する可能性があるエラー。"""


def error_info(response):
    try:
        err = response.json().get("error", {})
    except ValueError:
        err = {}
    return err.get("error_subcode"), bool(err.get("is_transient"))


def publish_container(creation_id, user_id, access_token):
    publish_url = f"https://graph.instagram.com/v21.0/{user_id}/media_publish"
    publish_params = {
        "creation_id": creation_id,
        "access_token": access_token,
    }
    for attempt in range(1, PUBLISH_MAX_ATTEMPTS + 1):
        response = requests.post(publish_url, params=publish_params)
        if response.ok:
            return
        subcode, _ = error_info(response)
        if subcode != PUBLISH_NOT_READY_SUBCODE or attempt == PUBLISH_MAX_ATTEMPTS:
            break
        print(f"[WARN] メディアの公開準備ができていないため再試行します "
              f"({attempt}/{PUBLISH_MAX_ATTEMPTS})", file=sys.stderr)
        time.sleep(PUBLISH_RETRY_WAIT)
    subcode, transient = error_info(response)
    if subcode in RECREATE_SUBCODES or transient:
        print(f"[ERROR] HTTP {response.status_code}: {response.text}", file=sys.stderr)
        raise RecreateContainer(f"publish failed (subcode={subcode})")
    raise_for_status_with_body(response)


def create_and_publish(media_type, filename, user_id, access_token, repo):
    """コンテナ作成 → 処理完了待ち → 公開 を1回行う。"""
    label = "動画" if media_type == "VIDEO" else "画像"
    url_key = "video_url" if media_type == "VIDEO" else "image_url"
    media_url = f"https://raw.githubusercontent.com/{repo}/main/{filename}"
    create_url = f"https://graph.instagram.com/v21.0/{user_id}/media"
    create_params = {
        url_key: media_url,
        "media_type": "STORIES",
        "access_token": access_token,
    }
    print(f"[DEBUG] {label}コンテナ作成中: {media_url}")
    response = requests.post(create_url, params=create_params)
    raise_for_status_with_body(response)
    creation_id = response.json()["id"]
    print(f"[DEBUG] コンテナ作成完了: creation_id={creation_id}")

    # 処理完了を待機
    for attempt in range(12):
        status_url = f"https://graph.instagram.com/v21.0/{creation_id}"
        status_params = {
            "fields": "status_code",
            "access_token": access_token,
        }
        status_resp = requests.get(status_url, params=status_params)
        raise_for_status_with_body(status_resp)
        status_code = status_resp.json().get("status_code")
        if status_code == "FINISHED":
            break
        elif status_code == "ERROR":
            raise RuntimeError(f"{label}処理エラー: {filename}")
        print(f"{label}処理中... ({attempt + 1}/12)")
        time.sleep(10)
    else:
        raise TimeoutError(f"{label}処理タイムアウト: {filename}")

    publish_container(creation_id, user_id, access_token)


def post_story(media_type, filename, user_id, access_token, repo):
    """ストーリーを投稿する。一時的な公開失敗時はコンテナを作り直して再試行する。"""
    label = "動画" if media_type == "VIDEO" else "画像"
    for attempt in range(1, POST_MAX_ATTEMPTS + 1):
        try:
            create_and_publish(media_type, filename, user_id, access_token, repo)
            print(f"投稿完了（{label}）: {filename}")
            return
        except RecreateContainer:
            if attempt == POST_MAX_ATTEMPTS:
                raise
            print(f"[WARN] 公開に失敗したため、{POST_RETRY_WAIT}秒後にコンテナを作り直して再試行します "
                  f"({attempt}/{POST_MAX_ATTEMPTS})", file=sys.stderr)
            time.sleep(POST_RETRY_WAIT)


def post_image_story(image_filename, user_id, access_token, repo):
    post_story("IMAGE", image_filename, user_id, access_token, repo)


def post_video_story(video_filename, user_id, access_token, repo):
    post_story("VIDEO", video_filename, user_id, access_token, repo)


def get_today_posted_media_types(user_id, access_token):
    """本日（JST）投稿済みストーリーの media_type を投稿順に返す（["IMAGE", "VIDEO", ...]）。

    cron-job.org（07:00）と GitHub Actions schedule（08:00）の二重起動時に、
    投稿予定のメディア構成（画像N本・動画M本）と突き合わせて未済分のみ補完投稿するために使う。
    """
    JST = timezone(timedelta(hours=9))
    today_jst = datetime.now(JST).date()

    url = f"https://graph.instagram.com/v21.0/{user_id}/stories"
    params = {"fields": "timestamp,media_type", "access_token": access_token}
    response = requests.get(url, params=params)
    if not response.ok:
        # 取得失敗時は「投稿済みなし」として扱う（本日未済前提で投稿）
        print(f"[WARNING] ストーリーズ確認に失敗: {response.text}")
        return []
    stories = response.json().get("data", [])
    posted = []
    for story in stories:
        ts = story.get("timestamp")
        mt = story.get("media_type")
        if ts and mt:
            story_date = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(JST).date()
            if story_date == today_jst:
                posted.append(mt)
    if posted:
        print(f"[DEBUG] 本日投稿済みメディア: {posted}")
    return posted


if __name__ == "__main__":
    user_id = os.environ.get("INSTAGRAM_USER_ID", "")
    access_token = os.environ.get("INSTAGRAM_ACCESS_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")

    missing = [name for name, val in [
        ("INSTAGRAM_USER_ID", user_id),
        ("INSTAGRAM_ACCESS_TOKEN", access_token),
        ("GITHUB_REPOSITORY", repo),
    ] if not val]
    if missing:
        print(f"[ERROR] 必須の環境変数が設定されていません: {', '.join(missing)}", file=sys.stderr)
        print("リポジトリの Settings > Secrets and variables > Actions で", file=sys.stderr)
        print("INSTAGRAM_USER_ID と INSTAGRAM_ACCESS_TOKEN を登録してください。", file=sys.stderr)
        sys.exit(1)

    print(f"[DEBUG] GITHUB_REPOSITORY={repo}")
    print(f"[DEBUG] INSTAGRAM_USER_ID={user_id}")

    JST = timezone(timedelta(hours=9))
    today = datetime.now(JST).date()

    # 休業日（お盆休み等）は一切投稿せずに正常終了する
    no_post_dates = load_no_post_dates()
    if today in no_post_dates:
        print(f"[SKIP] 本日 {today}（JST）は休業日のため投稿しません。")
        sys.exit(0)

    # GitHub の schedule は数時間遅れることがある。遅れて午後や夜に
    # その日の画像を投稿すると翌日まで表示が残り紛らわしいため、
    # schedule 起動で締切時刻を過ぎていたら投稿しない（手動実行は対象外）。
    now_jst = datetime.now(JST)
    if (os.environ.get("GITHUB_EVENT_NAME") == "schedule"
            and now_jst.hour >= SCHEDULE_CUTOFF_HOUR_JST):
        print(f"[SKIP] 予備実行が {now_jst:%H:%M} JST まで遅れたため投稿しません"
              f"（締切 {SCHEDULE_CUTOFF_HOUR_JST}:00）。")
        sys.exit(0)

    announcements = load_announcements_for(today)

    # 本日の投稿予定リストを構築（順序が再実行時のスキップ判定にも使われる）
    plan = build_plan(today, announcements)

    print(f"[DEBUG] 本日の投稿予定: {plan}")

    # 投稿済みメディア種別を取得（cron→Actions再実行時の二重投稿防止）
    posted = get_today_posted_media_types(user_id, access_token)
    posted_image_count = posted.count("IMAGE")
    posted_video_count = posted.count("VIDEO")

    image_skipped = 0
    video_skipped = 0
    for media_type, filename in plan:
        if media_type == "IMAGE":
            if image_skipped < posted_image_count:
                image_skipped += 1
                print(f"[SKIP] {filename}（画像は本日投稿済み）")
                continue
            print(f"本日の画像: {filename}")
            post_image_story(filename, user_id, access_token, repo)
        else:  # VIDEO
            if video_skipped < posted_video_count:
                video_skipped += 1
                print(f"[SKIP] {filename}（動画{video_skipped}本目は本日投稿済み）")
                continue
            print(f"動画投稿: {filename}")
            post_video_story(filename, user_id, access_token, repo)
