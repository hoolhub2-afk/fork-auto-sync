# fork-auto-sync

每 6 小时把你账号下的 **fork 仓库**同步到上游最新版本的小脚本。

只用 Python 3 标准库（`urllib` / `json` / `os` / `sys` / `argparse`），零依赖，一个文件就能跑。

## 它做什么

1. 列出账号下所有 fork（跳过归档 / 停用 / 不是 fork 的仓库）。
2. 对每个 fork，用 GitHub 的 compare 接口对比「上游默认分支」和「fork 默认分支」。
3. 只有同时满足 **落后上游（`behind_by > 0`）** 且 **没有自己的提交（`ahead_by == 0`）** 时，
   才调用 `POST /repos/{owner}/{repo}/merge-upstream` 让 GitHub 在服务端 fast-forward。
4. 其他情况一律跳过并打印原因，**从不 force push、从不覆盖你的提交**。

| 状态 | 含义 | 会改动仓库吗 |
| --- | --- | --- |
| `✓ 已同步` | 之前落后上游，已 fast-forward 到最新 | 是（仅快进） |
| `= 已是最新` | 与上游一致（或本地领先但未落后，保留你的提交） | 否 |
| `~ 跳过` | 与上游分叉 / 合并冲突 / 空仓库 / 上游已删除或无权访问 | 否 |
| `✗ 失败` | token 缺少写权限、仓库被停用、接口报错等，需要你看一眼 | 否 |

## 快速开始：GitHub Actions（推荐）

### 第 1 步：生成一个 PAT

PAT 只能在 **拥有那些 fork 的账号** 下创建。同步 `hoolhub2-afk` 的 fork 就在 `hoolhub2-afk` 里建：

- 经典 token：<https://github.com/settings/tokens/new>
  - 勾选 `repo`（同步私有 fork 必需）
  - 勾选 `workflow`（当 fork 里有 `.github/workflows/` 的改动需要同步时必需，否则 GitHub 会拒绝）
- 或者细粒度 token：<https://github.com/settings/personal-access-tokens/new>
  - Repository access → **All repositories**
  - Permissions → **Contents: Read and write**、**Workflows: Read and write**（同上，可选）、**Metadata: Read**

把 token 复制下来（`ghp_...` 或 `github_pat_...`），页面刷新后就看不到了。

### 第 2 步：存进仓库 Secret

本仓库 → **Settings → Secrets and variables → Actions → New repository secret**

- **Name**：`SYNC_TOKEN`
- **Secret**：粘贴刚才的 token

### 第 3 步：先预演，再开跑

本仓库 → **Actions → Sync forks → Run workflow**：

- 勾上 `dry_run` 先跑一次，只会打印「将同步哪些仓库」，一个都不会改；
- 确认没问题后不勾 `dry_run` 再跑一次，就是真同步。

之后 `cron: '0 */6 * * *'` 会每 6 小时自动跑一遍（UTC 时间，即北京时间 08:00 / 14:00 / 20:00 / 02:00 附近）。

### 为什么不能用默认的 `GITHUB_TOKEN`

GitHub Actions 自带的 `secrets.GITHUB_TOKEN` **作用域只有当前这个仓库**（`fork-auto-sync` 本身），
它拿不到你其他 fork 的读写权限，拿它调 `merge-upstream` 会直接返回
`403 Resource not accessible by integration`。

所以工作流里 `permissions: contents: read` 只是给 checkout 本仓库用的最小权限，
真正的跨仓库同步必须走你自己的 PAT（`SYNC_TOKEN`）。

### 顺便同步第二个账号 `IIXINGCHEN`

一个 PAT 只代表它所属的那个账号，所以 `hoolhub2-afk` 的 PAT 动不了 `IIXINGCHEN` 的仓库。两种做法：

**A. 两个账号都同步（推荐）**

1. 用 `IIXINGCHEN` 登录 GitHub，照第 1 步再建一个 PAT；
2. 在同一个仓库里再新增一个 Secret，名字 `SYNC_TOKEN_2`，值填它；
3. 工作流里的 `sync-second-account` 任务会自动启用，默认同步 `IIXINGCHEN`；
   想换账号就在 Run workflow 的 `users2` 输入框里改（也支持逗号分隔多个，但 token 必须对它们都有权限）。

**B. 只同步 `IIXINGCHEN`**

把 `SYNC_TOKEN` 直接换成 `IIXINGCHEN` 的 PAT，然后在 Run workflow 的 `users` 里填 `IIXINGCHEN`。
（不填 `users` 时脚本同步的是「token 所属账号」，所以换 token 后自动就是 `IIXINGCHEN`。）

## 备选：Linux 服务器上用 crontab

不想用 Actions，或者 fork 太多、想让同步发生在自己的机器上：

```bash
git clone https://github.com/hoolhub2-afk/fork-auto-sync.git ~/fork-auto-sync
cd ~/fork-auto-sync
python3 -m py_compile sync_forks.py                 # 语法自检

# 先预演，确认要动哪些仓库
GITHUB_TOKEN=ghp_xxx python3 sync_forks.py --dry-run

# 真跑一次
GITHUB_TOKEN=ghp_xxx python3 sync_forks.py
```

把 token 放进环境文件（不要写进 crontab 明文）：

```bash
install -m 600 /dev/null ~/.fork-sync.env
printf 'GITHUB_TOKEN=%s\nGITHUB_USERS=hoolhub2-afk,IIXINGCHEN\n' 'ghp_xxx' > ~/.fork-sync.env
```

包装脚本 `~/fork-auto-sync/run.sh`（`chmod +x`）：

```sh
#!/bin/sh
set -a; . "$HOME/.fork-sync.env"; set +a
exec /usr/bin/python3 "$HOME/fork-auto-sync/sync_forks.py" --delay 0.5 >> "$HOME/fork-sync.log" 2>&1
```

加进 crontab（`crontab -e`，这里是服务器本地时区，按需调整）：

```cron
0 */6 * * * /home/你的用户名/fork-auto-sync/run.sh
```

> 注意：`GITHUB_USERS` 里写多个账号时，token 必须对这些账号都有写权限，否则脚本会把它们记成「失败」。

## 参数与环境变量

| 参数 | 说明 |
| --- | --- |
| `--users LOGIN[,LOGIN]` | 要同步的账号，逗号分隔，可重复。默认读 `GITHUB_USERS`，都没有就用 token 所属账号 |
| `--dry-run` | 只检查、只打印，不调用 `merge-upstream` |
| `--delay 秒` | 每个仓库之间停顿，默认 `0.2`（fork 上百个时别设为 0，避免触发二级限流） |
| `--only PATTERN` | 只处理名字匹配的仓库（fnmatch 通配，可重复），调试单个仓库用 |
| `--exclude PATTERN` | 跳过名字匹配的仓库（同上） |
| `--api-url URL` | API 根地址，默认 `https://api.github.com`，GitHub Enterprise 用得上 |

| 环境变量 | 说明 |
| --- | --- |
| `GITHUB_TOKEN` / `GH_TOKEN` | 必填，PAT。出于安全考虑脚本**不提供 `--token` 参数**，避免 token 留在 shell 历史和进程列表里 |
| `GITHUB_USERS` | 默认账号列表，逗号分隔 |
| `GITHUB_STEP_SUMMARY` | GitHub Actions 自动设置，脚本会把结果写成一次任务摘要表格 |

## 输出与退出码

```
fork-auto-sync：token 来自环境变量 GITHUB_TOKEN，归属账号 hoolhub2-afk
目标账号：hoolhub2-afk｜模式：实际同步｜API：https://api.github.com

=== 账号 hoolhub2-afk ===
共 93 个仓库，其中 fork 88 个。
[1/88] hoolhub2-afk/new-api                        ✓ 已同步（fast-forward，落后 27 个提交）
[2/88] hoolhub2-afk/xiaogpt                        = 已是最新
...
================ 汇总 ================
账号 hoolhub2-afk        fork 88 个｜已同步 1｜已最新 60｜跳过 2｜失败 0
合计：已同步 1｜已最新 60｜跳过 2｜失败 0｜因归档/停用/过滤忽略 12
```

- 退出码 `0`：全部成功（包括无需同步、正常跳过）
- 退出码 `1`：至少一个仓库失败（缺权限、接口报错），需要处理

## 常见问题

**Q：日志里出现 `refusing to allow a GitHub App to create or update workflow '.github/workflows/xxx.yml' without 'workflows' permission`（HTTP 422）？**

这是最常碰到的情况：上游把 `.github/workflows/` 里的文件改了，而你的 token 没有 workflow 权限，
GitHub 就整次拒绝写入（fork 保持原样，不会坏）。处理办法：

- 经典 PAT：去 <https://github.com/settings/tokens> 编辑该 token，把 **`workflow`** 一并勾上；
- 细粒度 PAT：编辑 token 权限，加 **Workflows: Read and write**；
- 不想动 token：这些仓库用自己的账号在仓库页点 **Sync fork → Update branch** 手动同步。
（`hoolhub2-afk` 名下目前就有一批 fork 属于这种情况，所以第 2 步选 token 权限时最好一次给足。）

**Q：`Resource not accessible by integration` / `403`？**

token 没权限动那个仓库。要么 token 不属于该账号，要么缺 `Contents: write`（私有 fork 还需要能访问该仓库）。

**Q：Actions 里根本没按时跑？**

仓库 60 天无提交活动时 GitHub 会自动暂停 schedule，去 Actions 页点一次 **Run workflow** 恢复；
另外 cron 用的是 UTC，且偶尔延迟几分钟到几十分钟。

**Q：想在本地看它到底会动哪些仓库？**

`GITHUB_TOKEN=ghp_xxx python3 sync_forks.py --dry-run`，一个都不会改。

## 已知限制

- **只同步 fork 的默认分支**，fork 里的其他分支不处理。
- **有自己提交的 fork 永远不动**（这是设计）。这类 fork 需要你自己 `git rebase upstream/...` 再推。
- **冲突不自动解**：上游与 fork 冲突时 GitHub 返回 `409`，脚本保持仓库原样并记成「跳过」。
- **Actions 的 cron 是 UTC**，且高峰时段可能延迟几分钟到几十分钟。
- **仓库 60 天没有任何提交活动，GitHub 会自动暂停定时任务**。届时去 Actions 页点一次 **Run workflow**（或者随便改个文件提交）即可恢复。
- 上游是私有仓库时，token 必须对它也有读权限，否则会记成「跳过：无法与上游对比」。
- 上游改动过 `.github/workflows/` 而 token 没有 workflow 权限时，同步会被 GitHub 拒绝（422），需要补权限，见上面「常见问题」。
- fork 数量很多时（几百个）每次要跑几分钟，属正常；脚本已经做了分页、限流重试和请求间隔。
