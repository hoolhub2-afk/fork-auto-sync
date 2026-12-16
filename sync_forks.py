#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fork-auto-sync —— 把账号下的 fork 仓库同步到上游最新版本。

只用 Python 3 标准库（urllib / json / os / sys / argparse），零外部依赖。

安全策略（不会覆盖任何本地改动）：
  * 只同步「落后上游 (behind_by > 0) 且没有任何本地领先提交 (ahead_by == 0)」的 fork；
  * 本地有领先提交 (ahead_by > 0)、与上游分叉冲突 (409)、仓库停用、空仓库、
    上游已删除或无权访问、仓库被 GitHub 锁定（403 Repository has been locked）
    -> 一律跳过并打印原因；
  * 从不 force push。merge-upstream 由 GitHub 在服务端完成，
    没有本地提交时是 fast-forward，有冲突时 GitHub 直接返回 409 并保持原样。

用法：
    GITHUB_TOKEN=ghp_xxx python3 sync_forks.py                  # 同步 token 所属账号
    GITHUB_TOKEN=ghp_xxx python3 sync_forks.py --dry-run        # 只看会做什么
    GITHUB_TOKEN=ghp_xxx python3 sync_forks.py --users a,b      # 指定账号（token 需有权限）

退出码：0 = 全部成功（含无需同步）；1 = 至少一个仓库失败。
"""

import argparse
import fnmatch
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_API = "https://api.github.com"
USER_AGENT = "fork-auto-sync/1.0"
MAX_WAIT = 120  # 触发限流时最多等待的秒数，超过就放弃该请求


# --------------------------------------------------------------------------- #
# HTTP 基础
# --------------------------------------------------------------------------- #
class ApiError(Exception):
    """GitHub API 返回的错误（status == 0 表示网络/超时类错误）。"""

    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload

    def __str__(self):
        return "HTTP %s: %s" % (self.status, self.message) if self.status else self.message


def _decode(raw):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _wait_hint(headers, status):
    """限流场景下建议等待的秒数，0 表示无需等待。"""
    if headers is None:
        return 0
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(0, int(float(retry_after)))
        except (TypeError, ValueError):
            pass
    if status in (403, 429) and headers.get("X-RateLimit-Remaining") == "0":
        reset = headers.get("X-RateLimit-Reset")
        if reset and str(reset).isdigit():
            return max(0, int(reset) - int(time.time()) + 1)
    return 0


def request(api, token, path, method="GET", payload=None, retries=4, timeout=60):
    """发一个 API 请求，返回 (headers, 解析后的 JSON)。失败抛 ApiError。"""
    url = path if path.startswith("http") else api + path
    body = None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
        "Authorization": "Bearer " + token,
    }
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.headers, _decode(resp.read())
        except urllib.error.HTTPError as err:
            raw = err.read()
            parsed = _decode(raw)
            message = None
            if isinstance(parsed, dict):
                message = parsed.get("message")
            if not message:
                message = raw.decode("utf-8", "replace")[:300] if raw else "请求失败"
                message = message.strip() or "请求失败"
            wait = _wait_hint(err.headers, err.code)
            transient = err.code in (429, 500, 502, 503, 504)
            if attempt <= retries and (transient or 0 < wait <= MAX_WAIT):
                time.sleep(wait if wait else min(2 ** attempt, 20))
                continue
            if wait > MAX_WAIT:
                message = "%s（触发限流，需等待约 %d 秒，已放弃）" % (message, wait)
            raise ApiError(err.code, message, parsed)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            if attempt <= retries:
                time.sleep(min(2 ** attempt, 20))
                continue
            reason = getattr(err, "reason", err)
            raise ApiError(0, "网络错误：%s" % reason)


def _next_link(link_header):
    if not link_header:
        return None
    for part in str(link_header).split(","):
        segments = part.strip().split(";")
        if len(segments) < 2:
            continue
        url = segments[0].strip()
        if url.startswith("<") and url.endswith(">"):
            url = url[1:-1]
        for attr in segments[1:]:
            if attr.strip().replace(" ", "") in ('rel="next"', "rel=next"):
                return url
    return None


def paginate(api, token, path):
    """翻完所有分页，返回条目列表。"""
    items = []
    url = path
    while url:
        headers, data = request(api, token, url)
        if isinstance(data, list):
            items.extend(data)
        elif data is not None:
            items.append(data)
        url = _next_link(headers.get("Link"))
    return items


# --------------------------------------------------------------------------- #
# 业务逻辑
# --------------------------------------------------------------------------- #
def resolve_token():
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value, name
    sys.exit(
        "错误：没有找到 token。请设置环境变量 GITHUB_TOKEN 或 GH_TOKEN 后重试。\n"
        "  Linux/macOS: export GITHUB_TOKEN=ghp_xxx\n"
        "  Windows:     set GITHUB_TOKEN=ghp_xxx\n"
        "（出于安全考虑，本脚本不提供 --token 参数，避免 token 留在 shell 历史里。）"
    )


def whoami(api, token):
    _, data = request(api, token, "/user")
    if not isinstance(data, dict) or not data.get("login"):
        raise ApiError(0, "无法通过 /user 识别 token 所属账号")
    return data["login"]


def list_owned_repos(api, token, login, me):
    """列出 login 名下的全部仓库（含私有），只取自己拥有的。"""
    quoted = urllib.parse.quote(login, safe="")
    if me and login.lower() == me.lower():
        path = "/user/repos?affiliation=owner&per_page=100&sort=updated"
    else:
        path = "/users/%s/repos?type=owner&per_page=100&sort=updated" % quoted
    return paginate(api, token, path)


def _ref(owner, branch):
    return "%s:%s" % (urllib.parse.quote(owner, safe=""), urllib.parse.quote(branch, safe="/"))


def compare_refs(api, token, full, parent_full, parent_branch, default_branch):
    """返回 compare 结果：behind_by / ahead_by / status。"""
    parent_owner = parent_full.split("/")[0]
    head_owner = full.split("/")[0]
    base = _ref(parent_owner, parent_branch)
    head = _ref(head_owner, default_branch)
    path = "/repos/%s/compare/%s...%s" % (full, base, head)
    _, data = request(api, token, path)
    if not isinstance(data, dict):
        raise ApiError(0, "compare 返回了非预期内容")
    return data


LOCKED_MARKER = "repository has been locked"
LOCKED_REASON = "仓库已被 GitHub 锁定，无法写入"


def locked_error(err):
    """仓库被 GitHub 锁定（403 Repository has been locked）。

    锁定是 GitHub 对仓库本身施加的限制（如违反条款被冻结），不是 token 权限问题：
    任何写入都会被同样拒绝，重试或换 token 都无效，因此按「跳过」处理，不计失败。
    """
    return err.status == 403 and LOCKED_MARKER in (err.message or "").lower()


def merge_error_reason(err):
    """把 merge-upstream 的失败翻译成能直接照做的中文说明。"""
    message = err.message or ""
    lowered = message.lower()
    if locked_error(err):
        return "%s（%s）" % (LOCKED_REASON, message)
    if err.status == 422 and "workflows" in lowered:
        return (
            "上游改动了 .github/workflows/*，当前 token 没有 workflow 权限，GitHub 拒绝写入"
            "（经典 PAT 请勾 workflow，细粒度 PAT 请加 Workflows: Read and write；"
            "也可以用自己的账号在网页上点 Sync fork）"
        )
    if err.status == 422 and "no history in common" in lowered:
        return "fork 与上游没有共同历史，无法合并（建议删除后重新 fork）"
    if err.status == 422:
        return "无法合并（上游可能已删除该分支）：%s" % message
    if err.status == 403:
        return "token 缺少 Contents: write 权限：%s" % message
    if err.status == 404:
        return "仓库不存在或 token 无权访问：%s" % message
    return "同步失败：%s" % err


def merge_upstream(api, token, full, branch):
    _, data = request(
        api,
        token,
        "/repos/%s/merge-upstream" % full,
        method="POST",
        payload={"branch": branch},
    )
    return data or {}


class Account:
    """一个账号的同步过程与统计。"""

    def __init__(self, login):
        self.login = login
        self.total = 0          # fork 总数
        self.ignored = 0        # 被跳过不看（归档/停用/被 --only --exclude 过滤）
        self.synced = 0         # 已同步
        self.planned = 0        # dry-run 下「将同步」
        self.uptodate = 0       # 已是最新
        self.skipped = 0        # 安全跳过
        self.failed = 0         # 失败
        self.skipped_rows = []
        self.failed_rows = []
        self.synced_rows = []


def _say(text):
    print(text, flush=True)


def sync_account(api, token, login, args, me):
    acc = Account(login)
    _say("")
    _say("=== 账号 %s ===" % login)

    try:
        repos = list_owned_repos(api, token, login, me)
    except ApiError as err:
        acc.failed += 1
        acc.failed_rows.append(("-", "读取仓库列表失败：%s" % err))
        _say("读取仓库列表失败：%s" % err)
        return acc

    forks = [r for r in repos if isinstance(r, dict) and r.get("fork")]
    acc.total = len(forks)
    _say("共 %d 个仓库，其中 fork %d 个。" % (len(repos), len(forks)))

    index = 0
    considered = 0
    eligible = []
    for repo in forks:
        name = repo.get("name") or "?"
        if repo.get("archived") or repo.get("disabled") or repo.get("is_template"):
            acc.ignored += 1
            continue
        if args.only and not any(fnmatch.fnmatch(name, pat) for pat in args.only):
            acc.ignored += 1
            continue
        if args.exclude and any(fnmatch.fnmatch(name, pat) for pat in args.exclude):
            acc.ignored += 1
            continue
        eligible.append(repo)
    considered = len(eligible)

    for repo in eligible:
        name = repo.get("name") or "?"
        full = repo.get("full_name") or "%s/%s" % (login, name)

        index += 1
        prefix = "[%d/%d] %-46s" % (index, considered, full)

        try:
            detail = request(api, token, "/repos/%s" % full)[1] or {}
            parent = detail.get("parent") or {}
            default_branch = detail.get("default_branch")
            parent_full = parent.get("full_name")
            parent_branch = parent.get("default_branch") or default_branch
            disabled = bool(detail.get("disabled"))
        except ApiError as err:
            acc.failed += 1
            acc.failed_rows.append((full, "读取仓库信息失败：%s" % err))
            _say("%s ✗ 读取仓库信息失败：%s" % (prefix, err))
            _politely(args)
            continue

        if disabled:
            acc.skipped += 1
            acc.skipped_rows.append((full, "仓库已停用（disabled）"))
            _say("%s ~ 跳过：仓库已停用" % prefix)
            continue
        if not default_branch:
            acc.skipped += 1
            acc.skipped_rows.append((full, "空仓库（没有默认分支）"))
            _say("%s ~ 跳过：空仓库" % prefix)
            continue
        if not parent_full:
            acc.skipped += 1
            acc.skipped_rows.append((full, "找不到上游（上游已删除或不可访问）"))
            _say("%s ~ 跳过：找不到上游仓库（可能已删除）" % prefix)
            continue

        try:
            cmp = compare_refs(api, token, full, parent_full, parent_branch, default_branch)
        except ApiError as err:
            if err.status == 404:
                acc.skipped += 1
                acc.skipped_rows.append((full, "无法与上游对比（上游私有或无权访问）"))
                _say("%s ~ 跳过：无法与上游对比（%s）" % (prefix, err.message))
            else:
                acc.failed += 1
                acc.failed_rows.append((full, "compare 失败：%s" % err))
                _say("%s ✗ compare 失败：%s" % (prefix, err))
            _politely(args)
            continue

        behind = int(cmp.get("behind_by") or 0)
        ahead = int(cmp.get("ahead_by") or 0)

        if behind == 0:
            acc.uptodate += 1
            tip = "已是最新" if ahead == 0 else "已是最新（本地领先 %d 个提交，未改动）" % ahead
            _say("%s = %s" % (prefix, tip))
            _politely(args)
            continue

        if ahead > 0:
            acc.skipped += 1
            reason = "与上游分叉（本地领先 %d 个、落后 %d 个提交，不强推覆盖）" % (ahead, behind)
            acc.skipped_rows.append((full, reason))
            _say("%s ~ 跳过：%s" % (prefix, reason))
            _politely(args)
            continue

        # behind > 0 and ahead == 0：唯一可以安全同步的情况
        if args.dry_run:
            acc.planned += 1
            acc.synced_rows.append((full, "将同步（落后 %d 个提交）[dry-run]" % behind))
            _say("%s -> 将同步（落后 %d 个提交）[dry-run 未执行]" % (prefix, behind))
            _politely(args)
            continue

        try:
            result = merge_upstream(api, token, full, default_branch)
        except ApiError as err:
            if err.status == 409:
                acc.skipped += 1
                acc.skipped_rows.append((full, "合并冲突（GitHub 返回 409，仓库保持原样）"))
                _say("%s ~ 跳过：合并冲突，仓库保持原样" % prefix)
            elif locked_error(err):
                # 仓库被 GitHub 锁定：写不进去，但也不是缺权限，按跳过处理
                acc.skipped += 1
                acc.skipped_rows.append((full, LOCKED_REASON))
                _say("%s ~ 跳过：%s" % (prefix, LOCKED_REASON))
            else:
                reason = merge_error_reason(err)
                acc.failed += 1
                acc.failed_rows.append((full, reason))
                _say("%s ✗ %s" % (prefix, reason))
            _politely(args)
            continue

        merge_type = (result or {}).get("merge_type") or "unknown"
        if merge_type == "none":
            acc.uptodate += 1
            _say("%s = 上游无新内容（merge_type=none）" % prefix)
        else:
            acc.synced += 1
            acc.synced_rows.append((full, "已同步（%s，落后 %d 个提交）" % (merge_type, behind)))
            _say("%s ✓ 已同步（%s，落后 %d 个提交）" % (prefix, merge_type, behind))
        _politely(args)

    return acc


def _politely(args):
    if args.delay > 0:
        time.sleep(args.delay)


def print_summary(accounts, args):
    total_synced = sum(a.synced for a in accounts)
    total_planned = sum(a.planned for a in accounts)
    total_uptodate = sum(a.uptodate for a in accounts)
    total_skipped = sum(a.skipped for a in accounts)
    total_failed = sum(a.failed for a in accounts)
    total_ignored = sum(a.ignored for a in accounts)

    _say("")
    _say("================ 汇总 ================")
    for acc in accounts:
        _say(
            "账号 %-24s fork %d 个｜已同步 %d｜已最新 %d｜跳过 %d｜失败 %d"
            % (acc.login, acc.total, acc.synced, acc.uptodate, acc.skipped, acc.failed)
        )
        if args.dry_run:
            _say("  （dry-run：将同步 %d 个，未做任何改动）" % acc.planned)
    _say(
        "合计：已同步 %d｜已最新 %d｜跳过 %d｜失败 %d｜因归档/停用/过滤忽略 %d%s"
        % (
            total_synced,
            total_uptodate,
            total_skipped,
            total_failed,
            total_ignored,
            ("｜dry-run 将同步 %d" % total_planned) if args.dry_run else "",
        )
    )

    blocked = [(a.login, row) for a in accounts for row in a.skipped_rows]
    if blocked:
        _say("")
        _say("--- 跳过的仓库（未改动）---")
        for login, (full, reason) in blocked:
            _say("  %s：%s" % (full, reason))

    broken = [(a.login, row) for a in accounts for row in a.failed_rows]
    if broken:
        _say("")
        _say("--- 失败的仓库 ---")
        for login, (full, reason) in broken:
            _say("  %s：%s" % (full, reason))
        if any("workflow" in row[1].lower() for _, row in broken):
            _say("")
            _say(
                "提示：失败的仓库里有上游改动了 .github/workflows/* 的，换一个带 workflow 权限的 token"
                "（经典 PAT 勾 workflow；细粒度 PAT 加 Workflows: Read and write）再跑一次即可。"
            )

    _write_step_summary(accounts, args, total_synced, total_planned, total_uptodate,
                        total_skipped, total_failed)
    return total_failed


def _write_step_summary(accounts, args, synced, planned, uptodate, skipped, failed):
    """GitHub Actions 里生成任务摘要（本地运行时不做事）。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## fork 同步结果", ""]
    if args.dry_run:
        lines.append("> 本次为 dry-run，未做任何改动。")
        lines.append("")
    lines.append("| 指标 | 数量 |")
    lines.append("| --- | --- |")
    lines.append("| 已同步 | %d |" % synced)
    if args.dry_run:
        lines.append("| 将同步（dry-run） | %d |" % planned)
    lines.append("| 已是最新 | %d |" % uptodate)
    lines.append("| 跳过（未改动） | %d |" % skipped)
    lines.append("| 失败 | %d |" % failed)
    rows = [(full, text, "已同步") for a in accounts for full, text in a.synced_rows]
    rows += [(full, text, "跳过") for a in accounts for full, text in a.skipped_rows]
    rows += [(full, text, "失败") for a in accounts for full, text in a.failed_rows]
    if rows:
        lines += ["", "| 仓库 | 状态 | 说明 |", "| --- | --- | --- |"]
        for full, text, state in rows:
            lines.append("| `%s` | %s | %s |" % (full, state, text.replace("|", "/")))
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="sync_forks.py",
        description="把 GitHub fork 仓库同步到上游最新版本（只做安全的 fast-forward，绝不强推）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  GITHUB_TOKEN=ghp_xxx python3 sync_forks.py\n"
            "  GITHUB_TOKEN=ghp_xxx python3 sync_forks.py --dry-run\n"
            "  GITHUB_TOKEN=ghp_xxx python3 sync_forks.py --users hoolhub2-afk,IIXINGCHEN\n"
        ),
    )
    parser.add_argument(
        "--users",
        action="append",
        default=None,
        metavar="LOGIN[,LOGIN]",
        help="要同步的账号，逗号分隔，可重复；默认读环境变量 GITHUB_USERS，都没有则用 token 所属账号",
    )
    parser.add_argument("--dry-run", action="store_true", help="只检查、只打印，不真正合并")
    parser.add_argument("--delay", type=float, default=0.2, help="每个仓库之间的间隔秒数，默认 0.2")
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL") or DEFAULT_API,
                        help="API 根地址，默认 https://api.github.com（GitHub Enterprise 可改）")
    parser.add_argument("--only", action="append", default=None, metavar="PATTERN",
                        help="只处理名字匹配的仓库（fnmatch 通配，可重复）")
    parser.add_argument("--exclude", action="append", default=None, metavar="PATTERN",
                        help="跳过名字匹配的仓库（fnmatch 通配，可重复）")
    args = parser.parse_args(argv)

    api = args.api_url.rstrip("/")
    token, source = resolve_token()

    users = []
    raw_users = args.users if args.users is not None else [os.environ.get("GITHUB_USERS") or ""]
    for chunk in raw_users:
        for piece in str(chunk).replace(";", ",").split(","):
            piece = piece.strip().lstrip("@")
            if piece and piece.lower() not in [u.lower() for u in users]:
                users.append(piece)

    try:
        me = whoami(api, token)
    except ApiError as err:
        sys.exit("错误：无法验证 token（%s）。请检查 token 是否有效、是否过期。" % err)

    if not users:
        users = [me]

    _say("fork-auto-sync：token 来自环境变量 %s，归属账号 %s" % (source, me))
    _say("目标账号：%s｜模式：%s｜API：%s" % (
        ", ".join(users), "dry-run（只检查）" if args.dry_run else "实际同步", api))

    accounts = []
    for login in users:
        accounts.append(sync_account(api, token, login, args, me))

    failed = print_summary(accounts, args)
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("已中断。")
