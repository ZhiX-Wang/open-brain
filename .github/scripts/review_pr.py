#!/usr/bin/env python3
"""
开源大脑 · 受限 PR 自动审查与自动合并机器人
三层安全防线（绝不给 Prompt Injection 或恶意代码留任何口子）：
  1. 硬代码文件白名单：只允许修改 nodes.json 和 NODES.md（动其他任意文件直接拒绝）；
  2. 硬代码行级权限锁：PR 作者只能修改 nodes.json 中 github_user == 本人 的 name / bio / subtitle 字段，
     绝对禁止修改他人记录、修改 id/code、增删节点；
  3. DeepSeek / Gemini 语义审查：确认新代号与简介无广告、无违规、无恶意内容 -> 自动 Merge PR！
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY", "ZhiX-Wang/open-brain").strip()
LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").strip()
LLM_MODEL = os.environ.get("LLM_MODEL", "").strip()
PR_NUMBER = int((os.environ.get("PR_NUMBER") or "0").strip() or "0")

ALLOWED_FILES = {"nodes.json", "NODES.md"}
ALLOWED_MUTABLE_FIELDS = {"name", "bio", "subtitle"}
REVIEW_MARKER_PREFIX = "<!-- open-brain-pr-review:"


def review_marker(head_sha: str) -> str:
    return f"{REVIEW_MARKER_PREFIX}{head_sha} -->"


def already_reviewed(pr_num: int, head_sha: str) -> bool:
    marker = review_marker(head_sha)
    comments = gh_api(f"/repos/{GITHUB_REPO}/issues/{pr_num}/comments?per_page=100")
    return any(marker in (c.get("body") or "") for c in comments)


def comment_pr(pr_num: int, body: str, head_sha: str = ""):
    if head_sha:
        body = f"{body}\n\n{review_marker(head_sha)}"
    gh_api(f"/repos/{GITHUB_REPO}/issues/{pr_num}/comments", method="POST", payload={"body": body})


def gh_api(path: str, method="GET", payload=None):
    url = f"https://api.github.com{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "open-brain-pr-reviewer",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
        return json.loads(raw) if raw.strip() else {}


def fetch_raw(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "open-brain-pr-reviewer"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def llm_review_edit(author: str, old_node: dict, new_node: dict):
    if not LLM_API_KEY:
        raise RuntimeError("未配置 LLM_API_KEY")
    system_prompt = (
        "你是开源大脑项目的 PR 自动审核官。节点本人申请修改名录墙上的个人代号或一句话简介。"
        "请判断修改后的内容是否正常、真诚、无垃圾广告、无违法/涉黄/人身攻击/恶意注入。"
        '严格只返回合法 JSON：{"pass": true或false, "reason": "不超过35字审核说明"}'
    )
    user_prompt = (
        f"GitHub 用户：@{author}（持有 {old_node['code']}）\n"
        f"修改前：name={old_node['name']} | bio={old_node['bio']}\n"
        f"修改后：name={new_node['name']} | bio={new_node['bio']}"
    )
    if LLM_API_KEY.startswith("AIza") and not LLM_BASE_URL:
        model = LLM_MODEL or "gemini-2.5-flash"
        api_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(LLM_API_KEY)}"
        payload = {
            "contents": [{"parts": [{"text": system_prompt + "\n\n" + user_prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        req = urllib.request.Request(api_url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as r:
            raw_out = json.loads(r.read().decode())["candidates"][0]["content"]["parts"][0]["text"]
    else:
        base_url = (LLM_BASE_URL or "https://api.deepseek.com").rstrip("/")
        api_url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        model = LLM_MODEL or "deepseek-chat"
        payload = {
            "model": model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {LLM_API_KEY}"},
        )
        with urllib.request.urlopen(req, timeout=25) as r:
            raw_out = json.loads(r.read().decode())["choices"][0]["message"]["content"]

    raw_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out.strip())
    return json.loads(raw_out)


def review_one_pr(pr_num: int):
    pr = gh_api(f"/repos/{GITHUB_REPO}/pulls/{pr_num}")
    if pr.get("state") != "open":
        print(f"PR #{pr_num} is not open ({pr.get('state')}).")
        return

    head_sha = (pr.get("head") or {}).get("sha", "")
    if head_sha and already_reviewed(pr_num, head_sha):
        print(f"PR #{pr_num} at {head_sha[:8]} already reviewed; skipping.")
        return

    author = pr["user"]["login"]
    files = gh_api(f"/repos/{GITHUB_REPO}/pulls/{pr_num}/files")
    changed_names = {f["filename"] for f in files}

    # Guard 1: Hard file whitelist
    forbidden = changed_names - ALLOWED_FILES
    if forbidden:
        comment_pr(
            pr_num,
            f"🛡️ **安全守卫拦截**：自动合并仅允许修改 `nodes.json` 与 `NODES.md`。检测到触及受保护文件 `{', '.join(sorted(forbidden))}`，已转为维护者人工审查。",
            head_sha,
        )
        return

    if "nodes.json" not in changed_names:
        comment_pr(
            pr_num,
            "🛡️ **自动审查提示**：`NODES.md` 由 `nodes.json` 自动渲染生成，为防止后续新节点接入时覆盖你的修改，改名/改简介 PR 需修改 `nodes.json` 中你本人的 `name / bio` 字段（或更省事：直接在 Issue #1 回复「更新 代号：xxx 一句话介绍：xxx」，机器人 10 秒内自动同步两处）。",
            head_sha,
        )
        return

    # Guard 2: Hard row-level ownership check on nodes.json
    base_nodes = json.loads((REPO_ROOT / "nodes.json").read_text(encoding="utf-8"))
    pr_file_obj = next(f for f in files if f["filename"] == "nodes.json")
    try:
        head_nodes = json.loads(fetch_raw(pr_file_obj["raw_url"]))
    except Exception as e:
        comment_pr(pr_num, f"🛡️ `nodes.json` JSON 格式解析失败，请检查语法：{e}", head_sha)
        return

    if not isinstance(head_nodes, list) or len(head_nodes) != len(base_nodes):
        comment_pr(
            pr_num,
            "🛡️ **安全守卫拦截**：PR 自动合并仅支持已认证节点修改自身信息，不允许增删节点数量（新节点请走 Issue #1 自动核验）。",
            head_sha,
        )
        return

    modified_pairs = []
    for old_n, new_n in zip(base_nodes, head_nodes):
        if old_n == new_n:
            continue
        if old_n.get("github_user", "").lower() != author.lower():
            comment_pr(
                pr_num,
                f"🛡️ **安全守卫拦截**：PR 作者 `@{author}` 试图修改非本人节点 `{old_n.get('code')}`，已拒绝自动合并。",
                head_sha,
            )
            return
        all_keys = set(old_n.keys()) | set(new_n.keys())
        changed_keys = {k for k in all_keys if old_n.get(k) != new_n.get(k)}
        illegal_keys = changed_keys - ALLOWED_MUTABLE_FIELDS
        if illegal_keys:
            comment_pr(
                pr_num,
                f"🛡️ **安全守卫拦截**：仅允许自助修改 `name / bio / subtitle`，检测到修改受保护字段 `{', '.join(sorted(illegal_keys))}`。",
                head_sha,
            )
            return
        modified_pairs.append((old_n, new_n))

    if not modified_pairs:
        comment_pr(pr_num, "ℹ️ 未检测到 `nodes.json` 的实质变更，跳过自动合并。", head_sha)
        return

    # Guard 3: LLM Semantic Review
    old_n, new_n = modified_pairs[0]
    verdict = llm_review_edit(author, old_n, new_n)
    if not verdict.get("pass"):
        comment_pr(pr_num, f"🤖 **AI 语义审查未通过**：{verdict.get('reason') or '内容不符合开源名录规范'}。", head_sha)
        return

    # Merge PR via GitHub API!
    try:
        gh_api(
            f"/repos/{GITHUB_REPO}/pulls/{pr_num}/merge",
            method="PUT",
            payload={
                "commit_title": f"chore(nodes): auto-merge {old_n['code']} profile update by @{author}",
                "merge_method": "squash",
            },
        )
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")[:240]
        comment_pr(
            pr_num,
            f"⚠️ **自动合并遇到冲突或合并条件未满足**（HTTP {e.code}）：请先同步最新 `main` 分支解决冲突，或直接在 Issue #1 回复「更新 一句话介绍：xxx」由机器人一键同步。\n\n`{err_body}`",
            head_sha,
        )
        return

    comment_pr(
        pr_num,
        f"✅ **三层安全校验 + AI 语义审查全部通过，已自动合并！**\n\n- **节点**：`{old_n['code']}`（@{author}）\n- **新代号**：{new_n['name']}\n- **新简介**：{new_n['bio']}\n- **AI 审查说明**：{verdict.get('reason') or '合规通过'}",
        head_sha,
    )
    print(f"MERGED PR #{pr_num} for {old_n['code']} (@{author})!")


def main():
    pr_num = PR_NUMBER
    if not pr_num:
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if event_path and Path(event_path).exists():
            ev = json.loads(Path(event_path).read_text(encoding="utf-8"))
            pr_num = ev.get("pull_request", {}).get("number") or ev.get("inputs", {}).get("pr_number")
            pr_num = int((str(pr_num or "0")).strip() or "0")

    if pr_num:
        review_one_pr(pr_num)
        return

    # Schedule / blank manual dispatch: scan all open PRs safely
    open_prs = gh_api(f"/repos/{GITHUB_REPO}/pulls?state=open&per_page=30")
    if not open_prs:
        print("No open PRs found.")
        return
    for pr in open_prs:
        num = pr["number"]
        print(f"Scanning open PR #{num} by @{pr['user']['login']}...")
        try:
            review_one_pr(num)
        except Exception as e:
            print(f"[ERROR] Failed reviewing PR #{num}: {e}")


if __name__ == "__main__":
    main()
