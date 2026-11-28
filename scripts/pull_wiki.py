"""Download the authenticated SnS wiki snapshot using Python's standard library."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request


ROOT = Path(__file__).resolve().parent.parent
CATEGORIES = ("characters", "cards", "skills", "traits", "statuses", "races", "templates", "terms")
DISPLAY_FIELDS = ("name", "description", "limitation", "comment")
STARTUP_CONFIG = ROOT / "config/sync.local.json"
STARTUP_PRESENTATION = ROOT / "data/wiki/presentation_zh_CN.json"
SERVER_PRESENTATION = ROOT / "content/presentation_zh_CN.json"


class DownloadError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DownloadError("接口发生重定向，请在配置中填写最终服务地址。")


def download(base_url, token, timeout):
    parsed = urllib.parse.urlsplit(base_url)
    local_http = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if not parsed.hostname or not (parsed.scheme == "https" or local_http):
        raise DownloadError("base_url 必须是 HTTPS 地址（本地 localhost/127.0.0.1 可用 HTTP）。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise DownloadError("base_url 不应包含账号、密码、查询参数或片段。")
    if not token or "\r" in token or "\n" in token:
        raise DownloadError("请填写 token 或设置 API_TOKEN 环境变量。")
    url = base_url.rstrip("/")
    if not url.endswith("/api/data"):
        url += "/api/data"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "sns-wiki-pull/1.0",
    })
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            snapshot = json.load(response)
    except urllib.error.HTTPError as exc:
        raise DownloadError(f"下载失败：HTTP {exc.code}（401/403 请检查 token）。") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DownloadError("连接失败，请检查地址、网络及超时时间。") from None
    except (ValueError, UnicodeError):
        raise DownloadError("接口未返回有效 JSON。") from None
    if (not isinstance(snapshot, dict) or type(snapshot.get("revision")) is not int
            or snapshot["revision"] < 0 or not isinstance(snapshot.get("server_time"), str)):
        raise DownloadError("接口响应缺少有效的 revision 或 server_time。")
    data = snapshot.get("data")
    if not isinstance(data, dict) or any(not isinstance(data.get(key), list) for key in CATEGORIES):
        raise DownloadError("接口响应缺少完整的 8 类数据列表。")
    return snapshot


def save_snapshot(snapshot, output):
    """Replace one complete snapshot atomically, keeping the previous file on failure."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent,
                                         prefix=".wiki-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def build_presentation(snapshot, baseline):
    bundle = json.loads(baseline.read_text(encoding="utf-8-sig"))
    if (not isinstance(bundle, dict) or bundle.get("formatVersion") != 1 or bundle.get("locale") != "zh-CN"
            or not isinstance(bundle.get("data"), dict)):
        raise DownloadError("内置显示文案格式无效。")
    bundle["wikiRevision"] = snapshot["revision"]
    wiki = snapshot["data"]
    data = bundle["data"]

    def copy_display_fields(entry, row, section):
        for field in DISPLAY_FIELDS:
            if isinstance(row.get(field), str) and row[field].strip():
                entry[field] = row[field]
        # Negative Wiki codes describe symbolic cooldowns. Fixed values come
        # from the executable definitions pinned to the match.
        cd = row.get("cd")
        if section == "skills" and type(cd) is int:
            if cd < 0:
                entry["cd"] = cd
            else:
                entry.pop("cd", None)

    for section in (*CATEGORIES, "marks"):
        entries = data.setdefault(section, [])
        source = wiki.get(section, wiki["statuses"] if section == "marks" else [])
        by_id = {row["id"]: row for row in source}
        by_uuid = {row["uuid"]: row for row in source if row.get("uuid")}
        matched = set()
        for entry in entries:
            row = (by_uuid.get(entry["id"]) or by_uuid.get(entry.get("wikiUuid"))
                   or by_id.get(entry.get("wikiId", entry["id"])))
            if row is None:
                continue
            matched.add(row["id"])
            copy_display_fields(entry, row, section)
        # Generated marks stay in their authored category. Only append Wiki
        # entries where the source actually publishes that category.
        for row in wiki.get(section, []):
            if row["id"] in matched:
                continue
            entry = {"id": row.get("uuid") or row["id"]}
            if row.get("uuid"):
                entry["wikiId"] = row["id"]
            copy_display_fields(entry, row, section)
            entries.append(entry)

    def add_labels(value):
        if isinstance(value, list):
            for item in value:
                add_labels(item)
        if isinstance(value, dict):
            label = value.get("label")
            if isinstance(label, str) and label.strip():
                code = hashlib.sha256(label.encode("utf-8")).hexdigest()
                bundle.setdefault("labelCodes", {}).setdefault("text_" + code, label)
            for item in value.values():
                add_labels(item)

    content_path = ROOT / (os.environ.get("GAME_CONTENT_PATH") or "content/content_items.json")
    add_labels(json.loads(content_path.read_text(encoding="utf-8-sig")))
    return bundle


def main():
    parser = argparse.ArgumentParser(description="拉取 SnS 云端 wiki 全量数据（只读，不写回云端）。")
    parser.add_argument("--config", type=Path, default=(
        STARTUP_CONFIG if STARTUP_CONFIG.is_file() else ROOT / "scripts/wiki.local.json"
    ))
    parser.add_argument("--base-url", help="覆盖配置中的服务地址")
    parser.add_argument("--output", type=Path, default=ROOT / "data/wiki/snapshot.json")
    parser.add_argument("--sync-presentation", type=Path, metavar="CLIENT_JSON",
                        help="同步客户端内置显示文案，并将同一份文案发布到服务端内容目录")
    parser.add_argument("--startup", action="store_true", help="将服务端显示文案更新到独立缓存")
    parser.add_argument("--timeout", type=float, default=30, help="请求超时秒数，默认 30")
    args = parser.parse_args()
    try:
        if args.timeout <= 0:
            raise DownloadError("timeout 必须大于 0。")
        config = {}
        if args.config.exists():
            config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            raise DownloadError("配置必须是 JSON 对象。")
        base_url = (args.base_url or os.environ.get("API_BASE_URL")
                    or config.get("API_BASE_URL") or config.get("base_url", ""))
        token = (os.environ.get("API_TOKEN")
                 or config.get("API_TOKEN") or config.get("token", ""))
        if not isinstance(base_url, str) or not isinstance(token, str):
            raise DownloadError("base_url 和 token 必须是字符串。")
        snapshot = download(base_url.strip(), token.strip(), args.timeout)
        if args.startup:
            presentation = build_presentation(snapshot, SERVER_PRESENTATION)
        save_snapshot(snapshot, args.output)
        if args.startup:
            save_snapshot(presentation, STARTUP_PRESENTATION)
        if args.sync_presentation is not None:
            presentation = build_presentation(snapshot, args.sync_presentation)
            save_snapshot(presentation, args.sync_presentation)
            save_snapshot(presentation, SERVER_PRESENTATION)
    except DownloadError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print("错误：配置读取或文件保存失败，请检查 JSON 格式及文件权限。", file=sys.stderr)
        return 1
    print(f"已保存：{args.output.resolve()}")
    print("；".join(f"{key}: {len(snapshot['data'][key])}" for key in CATEGORIES))
    if args.sync_presentation is not None:
        print("显示文案已同步到客户端及 content/presentation_zh_CN.json。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
