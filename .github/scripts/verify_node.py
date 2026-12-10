#!/usr/bin/env python3
"""
开源大脑 · 自动核验与发号机器人（代码前置防线 + 大模型语义评审）
支持自动识别：
  - DeepSeek API Key (sk-...) -> https://api.deepseek.com/chat/completions (deepseek-chat)
  - Gemini API Key (AIza...)  -> generativelanguage.googleapis.com (gemini-2.5-flash)
  - 自定义 OpenAI 兼容接口（可选环境变量 LLM_BASE_URL / LLM_MODEL）
"""

import base64
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
NODES_JSON = REPO_ROOT / "nodes.json"
NODES_MD = REPO_ROOT / "NODES.md"

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY", "ZhiX-Wang/open-brain").strip()
LLM_API_KEY = os.environ.get("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").strip()
LLM_MODEL = os.environ.get("LLM_MODEL", "").strip()
TARGET_ISSUE_NUMBER = int(os.environ.get("TARGET_ISSUE_NUMBER", "1"))


def http_req(url: str, headers=None, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="ignore")


def gh_api(path: str, method="GET", payload=None):
    url = f"https://api.github.com{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "open-brain-node-verifier",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def post_issue_comment(issue_num: int, body: str):
    if not GITHUB_TOKEN:
        print("[DRY-RUN COMMENT]\n", body)
        return
    gh_api(f"/repos/{GITHUB_REPO}/issues/{issue_num}/comments", method="POST", payload={"body": body})


def parse_submission(comment_body: str, gh_user: str):
    urls = re.findall(r"https?://[^\s\)）\]>\"']+", comment_body)
    # Strip trailing punctuation
    clean_urls = [u.rstrip(".,;。，；!！") for u in urls]
    # Filter out links to Node #000's own repo unless it's the only one
    primary_url = None
    for u in clean_urls:
        if "ZhiX-Wang/open-brain" not in u and "unicornthu.com" not in u:
            primary_url = u
            break
    if not primary_url and clean_urls:
        primary_url = clean_urls[0]

    name_m = re.search(r"(?:代号|昵称|名字|称呼)[^：:\n]{0,16}[：:]\s*([^\n\r]{1,40})", comment_body)
    bio_m = re.search(r"(?:一句话介绍|简介|介绍|宣言)[^：:\n]{0,16}[：:]\s*([^\n\r]{2,140})", comment_body)

    name = name_m.group(1).strip().strip("*` ") if name_m else gh_user
    bio = bio_m.group(1).strip().strip("*` ") if bio_m else ""
    return name, bio, primary_url


def fetch_target_content(url: str):
    """Fetch public content from GitHub repo or any public webpage."""
    m_gh = re.match(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", url)
    if m_gh:
        owner, repo = m_gh.group(1), m_gh.group(2).rstrip("/")
        if repo.endswith(".git"):
            repo = repo[:-4]
        try:
            meta = gh_api(f"/repos/{owner}/{repo}")
        except urllib.error.HTTPError as e:
            return False, f"GitHub 仓库无法公开访问（HTTP {e.code}），请确认仓库已设为 Public。"
        except Exception as e:
            return False, f"GitHub 仓库读取失败：{e}"

        snippets = [f"Repo: {owner}/{repo} | Description: {meta.get('description') or ''}"]
        # Read README
        try:
            rd = gh_api(f"/repos/{owner}/{repo}/readme")
            txt = base64.b64decode(rd.get("content", "")).decode("utf-8", errors="ignore")
            snippets.append("=== README.md ===\n" + txt[:2500])
        except Exception:
            pass
        # Read up to 4 markdown files in root or docs/
        for folder in ["docs", ""]:
            try:
                items = gh_api(f"/repos/{owner}/{repo}/contents/{folder}")
                if isinstance(items, list):
                    md_items = [x for x in items if x.get("name", "").endswith(".md") and x.get("name") not in ("README.md", "NODES.md")]
                    for item in md_items[:4]:
                        raw_url = item.get("download_url")
                        if raw_url:
                            _, ftxt = http_req(raw_url, headers={"User-Agent": "open-brain-verifier"}, timeout=15)
                            snippets.append(f"=== {item['path']} ===\n" + ftxt[:1800])
            except Exception:
                pass
        combined = "\n\n".join(snippets)
        # Hard check: reject unedited fork of Node #000
        if owner.lower() != "zhix-wang" and "unicornthu.com" in combined and "王志旭" in combined and combined.count("王志旭") >= 2:
            return False, "检测到该仓库仍保留 0 号节点（王志旭 / unicornthu.com）的原文内容，请先替换为属于你自己的个人上下文文档后再重新回复登记。"
        if len(combined.strip()) < 120:
            return False, "仓库公开文档内容过少（疑似空仓库），请至少写入你自己的基础个人设定或思考文档后再登记。"
        return True, combined[:7000]

    # General public webpage (Feishu Wiki, Notion, personal blog, etc.)
    try:
        status, raw_html = http_req(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            timeout=20,
        )
        if status != 200:
            return False, f"链接返回 HTTP {status}，无法公开访问。"
    except urllib.error.HTTPError as e:
        return False, f"链接无法匿名访问（HTTP {e.code}），如为飞书/Notion 文档请先开启「互联网获得链接的人可阅读」。"
    except Exception as e:
        return False, f"链接访问失败：{e}"

    # Strip scripts/styles and extract readable text
    cleaned = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    title_m = re.search(r"<title[^>]*>(.*?)</title>", cleaned, flags=re.S | re.I)
    title = html.unescape(title_m.group(1)).strip() if title_m else ""
    text = html.unescape(re.sub(r"<[^>]+>", " ", cleaned))
    text = re.sub(r"\s+", " ", text).strip()

    # Check obvious login wall on Feishu/Notion
    if any(k in title for k in ["登录", "Sign in", "Login", "无权限", "404"]) and len(text) < 400:
        return False, "页面似乎需要登录或无权限访问，请确认已开启「互联网获得链接的人可阅读」后再重新回复。"

    content = f"URL: {url}\nTitle: {title}\nContent:\n{text[:5500]}"
    if len(text) < 80:
        return False, "页面提取到的公开正文过少（可能是纯前端登录墙或空白页），请确认链接支持匿名公开阅读。"
    return True, content


def call_llm_verify(name: str, bio: str, url: str, content: str):
    if not LLM_API_KEY:
        raise RuntimeError("未配置 LLM_API_KEY Secret，请在仓库 Settings -> Secrets -> Actions 中添加 LLM_API_KEY。")

    system_prompt = (
        "你是「全网活人开源（开源大脑）」项目的自动核验官。你的任务是审核申请者提交的公开链接内容，"
        "判断它是否属于一个真实人类主动开源的个人上下文/思考/知识库/个人操作系统/个人主页（不限工具，不限必须用四文档结构）。\n"
        "拒绝以下情况：1) 明显广告/引流垃圾页/无关商业网站；2) 纯空壳模板且没有填写任何个人内容；"
        "3) 原样复制 0 号节点（王志旭/独角兽）文档未改成自己内容的；4) 无法访问的登录墙或错误页。\n"
        "对于真诚搭建、哪怕刚刚起步还很粗糙的个人开源文档/知识库/主页，应予以鼓励并通过。\n"
        "严格只返回一段合法 JSON（不要 Markdown 代码块），字段如下：\n"
        '{"pass": true或false, "reason": "不超过40字的具体审核理由或整改建议", "welcome": "若通过，写一句不超过28字、克制酷感不油腻的欢迎评语", "summary": "若申请者未写简介，根据内容提炼一句不超过35字的简介"}'
    )
    user_prompt = f"申请者代号：{name}\n申请者自述简介：{bio or '（未填写）'}\n提交链接：{url}\n\n抓取到的公开页面内容如下：\n{content}"

    # Auto-detect Gemini vs OpenAI-compatible (DeepSeek default)
    if LLM_API_KEY.startswith("AIza") and not LLM_BASE_URL:
        model = LLM_MODEL or "gemini-2.5-flash"
        api_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(LLM_API_KEY)}"
        payload = {
            "contents": [{"parts": [{"text": system_prompt + "\n\n" + user_prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        }
        _, resp_txt = http_req(
            api_url,
            headers={"Content-Type": "application/json"},
            data=json.dumps(payload).encode("utf-8"),
            timeout=30,
        )
        resp = json.loads(resp_txt)
        raw_out = resp["candidates"][0]["content"]["parts"][0]["text"]
    else:
        base_url = (LLM_BASE_URL or "https://api.deepseek.com").rstrip("/")
        if not base_url.endswith("/chat/completions"):
            api_url = f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/chat/completions"
        else:
            api_url = base_url
        model = LLM_MODEL or "deepseek-chat"
        payload = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }
        _, resp_txt = http_req(
            api_url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {LLM_API_KEY}",
            },
            data=json.dumps(payload).encode("utf-8"),
            timeout=30,
        )
        resp = json.loads(resp_txt)
        raw_out = resp["choices"][0]["message"]["content"]

    raw_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out.strip())
    return json.loads(raw_out)


def render_nodes_md(nodes: list) -> str:
    total = len(nodes)
    next_id = max(n["id"] for n in nodes) + 1
    next_code = f"%23{next_id:03d}"

    rows = []
    for n in nodes:
        nid = f"%23{n['id']:03d}"
        badge_color = "D94826" if n["id"] == 0 else "111111"
        sub_tag = "GENESIS" if n["id"] == 0 else "VERIFIED"
        subtitle = html.escape(n.get("subtitle") or f"@{n.get('github_user', '')}")
        name = html.escape(n["name"])
        bio = html.escape(n["bio"])
        links_html = " · ".join(
            f'<a href="{html.escape(lk["url"])}">{html.escape(lk["label"])}</a>'
            for lk in n.get("links", [])
        )
        rows.append(
            f"""    <tr>
      <td align="center">
        <img src="https://img.shields.io/badge/NODE-{nid}-{badge_color}?style=for-the-badge" alt="Node #{n['id']:03d}" /><br />
        <sub><code>{sub_tag}</code></sub>
      </td>
      <td>
        <strong>{name}</strong><br />
        <sub>{subtitle}</sub>
      </td>
      <td>{bio}</td>
      <td align="center">{links_html}</td>
      <td align="center"><code>{n['joined_at']}</code></td>
    </tr>"""
        )

    # Always show next open slot
    rows.append(
        f"""    <tr>
      <td align="center">
        <img src="https://img.shields.io/badge/NODE-{next_code}-333333?style=for-the-badge" alt="Node #{next_id:03d}" /><br />
        <sub><code>OPEN SLOT</code></sub>
      </td>
      <td>
        <em>虚位以待</em><br />
        <sub>下一个开源节点</sub>
      </td>
      <td><em>前往 <a href="https://github.com/ZhiX-Wang/open-brain/issues/{TARGET_ISSUE_NUMBER}">Issues 节点登记处</a> 回复链接，10 秒自动核验入墙</em></td>
      <td align="center"><code>WAITING...</code></td>
      <td align="center"><code>—</code></td>
    </tr>"""
    )

    return f"""<div align="center">

<br />

# ⟁ OPEN-SOURCE HUMAN · 创世节点名录墙

**全网活人开源网络（Open Brain Network）**

<p>
  <img src="https://img.shields.io/badge/ACTIVE_NODES-{total}_%2F_%E2%88%9E-111111?style=flat-square&labelColor=D94826" alt="Active Nodes" />
  <img src="https://img.shields.io/badge/PROTOCOL-OPEN_%26_TOOL--AGNOSTIC-222222?style=flat-square" alt="Protocol" />
  <img src="https://img.shields.io/badge/NEXT_SLOT-NODE_{next_code}-D94826?style=flat-square" alt="Next Slot" />
</p>

> 不限工具（GitHub / 飞书知识库 / Notion / Obsidian / 个人主页），不限文档结构。<br />
> 只要**真实开源了你自己的思考与个人上下文系统（非空壳模板）**，即可按登记先后经 AI 自动核验领取永久编号。

<br />

</div>

---

## ◈ 已接入节点名录（按登记时间戳顺序永久分配）

<table>
  <thead>
    <tr>
      <th width="130" align="center">节点编号</th>
      <th width="180" align="left">节点代号</th>
      <th align="left">个人宣言 / 一句话介绍</th>
      <th width="210" align="center">公开大脑入口</th>
      <th width="110" align="center">接入日期</th>
    </tr>
  </thead>
  <tbody>
{chr(10).join(rows)}
  </tbody>
</table>

---

## ◈ 3 步认领你的永久节点编号（全自动 10 秒核验）

> [!TIP]
> **完全不懂 GitHub 怎么玩？** 直接复制 [README.md](./README.md) 里的**「一键接入提示词」**发给你的任意 AI（Gemini / ChatGPT / Claude / DeepSeek / 豆包均可），AI 会花 3 分钟一步步帮你生成属于你自己的开源大脑。

1. **公开你自己的上下文系统**：Fork 本仓库并替换成你自己的内容，或者用飞书公开知识库 / Notion / 个人主页发布（**请务必做好隐私脱敏**）；
2. **前往登记处报到**：在 **[Issues #{TARGET_ISSUE_NUMBER} 节点登记处](https://github.com/ZhiX-Wang/open-brain/issues/{TARGET_ISSUE_NUMBER})** 回复你的「代号 + 一句话介绍 + 公开链接」；
3. **AI 自动核验入墙**：机器人 10 秒内自动访问并核验内容真实性，通过后严格按时间顺序分配永久编号并写入本名录墙。

<br />

<div align="center">
<sub><i>既曰“降临派”，此之谓至激也。我们在开源的世界里见。</i></sub>
</div>
"""


def main():
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path or not Path(event_path).exists():
        print("No GITHUB_EVENT_PATH found; nothing to process.")
        return

    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    issue = event.get("issue", {})
    comment = event.get("comment", {})

    issue_num = issue.get("number")
    if issue_num != TARGET_ISSUE_NUMBER:
        print(f"Skipping issue #{issue_num} (only monitoring #{TARGET_ISSUE_NUMBER}).")
        return

    gh_user = comment.get("user", {}).get("login", "")
    user_type = comment.get("user", {}).get("type", "")
    comment_id = comment.get("id", 0)
    comment_body = comment.get("body", "").strip()

    if user_type == "Bot" or gh_user.endswith("[bot]"):
        print("Ignoring bot comment.")
        return

    nodes = json.loads(NODES_JSON.read_text(encoding="utf-8"))
    if any(n.get("comment_id") == comment_id for n in nodes):
        print(f"Comment {comment_id} already processed.")
        return

    name, bio, primary_url = parse_submission(comment_body, gh_user)
    if not primary_url:
        post_issue_comment(
            issue_num,
            f"@{gh_user} 未在回复中识别到公开链接（需以 `https://` 开头）。请按格式附带你的 GitHub 仓库 / 飞书公开知识库 / 个人主页链接后重新回复一条即可自动核验。",
        )
        return

    # Existing user self-service update (name / bio) on Issue #1
    existing_node = next((n for n in nodes if n.get("github_user", "").lower() == gh_user.lower()), None)
    if existing_node and gh_user != "ZhiX-Wang":
        if any(k in comment_body for k in ["更新", "修改", "改名", "更正"]) or (name != gh_user) or bio:
            new_name = name if name != gh_user else existing_node["name"]
            new_bio = bio if bio else existing_node["bio"]
            verdict = call_llm_verify(
                new_name,
                new_bio,
                existing_node["primary_url"],
                f"已认证节点 {existing_node['code']} 申请更新个人展示信息。\n旧代号：{existing_node['name']} -> 新代号：{new_name}\n旧简介：{existing_node['bio']} -> 新简介：{new_bio}",
            )
            if verdict.get("pass"):
                existing_node["name"] = new_name
                existing_node["bio"] = new_bio
                existing_node["comment_id"] = comment_id
                NODES_JSON.write_text(json.dumps(nodes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                NODES_MD.write_text(render_nodes_md(nodes), encoding="utf-8")
                post_issue_comment(
                    issue_num,
                    f"✅ **信息已更新！** @{gh_user} 的 **`{existing_node['code']}`** 已自动同步至 `NODES.md`：\n- **代号**：{new_name}\n- **简介**：{new_bio}",
                )
            else:
                post_issue_comment(issue_num, f"@{gh_user} 本次信息更新未通过语义审核：{verdict.get('reason') or '内容不合规'}")
            return
        post_issue_comment(issue_num, f"@{gh_user} 你已经持有 **`{existing_node['code']}`**。如需修改代号或简介，直接在本帖回复「更新 代号：xxx 一句话介绍：xxx」即可自动生效。")
        return

    # Dedupe check by URL
    norm_url = primary_url.rstrip("/").lower()
    if any(n.get("primary_url", "").rstrip("/").lower() == norm_url for n in nodes):
        post_issue_comment(issue_num, f"@{gh_user} 该链接已经登记过节点编号啦，无需重复提交。")
        return

    # Layer 1: Fetch & Hard Filter
    ok, content_or_err = fetch_target_content(primary_url)
    if not ok:
        post_issue_comment(
            issue_num,
            f"@{gh_user} 自动初审未通过：{content_or_err}\n\n调整好后在本帖重新回复一条即可触发再次核验。",
        )
        return

    # Layer 2: LLM Semantic Verification
    try:
        verdict = call_llm_verify(name, bio, primary_url, content_or_err)
    except Exception as e:
        print(f"[ERROR] LLM verify failed: {e}")
        post_issue_comment(
            issue_num,
            f"@{gh_user} 收到登记！自动语义核验服务暂时不可用（`{str(e)[:120]}`），已保留你的回复时间戳，待维护者检查后顺位补发编号。",
        )
        sys.exit(1)

    if not verdict.get("pass"):
        reason = verdict.get("reason") or "未检测到足够的个人开源上下文内容。"
        post_issue_comment(
            issue_num,
            f"@{gh_user} 本次 AI 核验暂未通过：{reason}\n\n补充属于你自己的内容并确认公开可读后，在本帖重新回复一次即可自动复审。",
        )
        return

    # Layer 3: Assign next sequential Node ID & Update NODES.md
    next_id = max(n["id"] for n in nodes) + 1
    node_code = f"Node #{next_id:03d}"
    final_bio = bio or verdict.get("summary") or "已接入开源大脑网络的个人节点。"
    today_bj = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)).strftime("%Y-%m-%d")

    link_label = "GitHub" if "github.com" in norm_url else ("飞书" if "feishu.cn" in norm_url else "开源大脑")
    nodes.append(
        {
            "id": next_id,
            "code": node_code,
            "name": name,
            "subtitle": f"@{gh_user}",
            "bio": final_bio,
            "links": [{"label": link_label, "url": primary_url}],
            "github_user": gh_user,
            "primary_url": primary_url,
            "joined_at": today_bj,
            "comment_id": comment_id,
        }
    )

    NODES_JSON.write_text(json.dumps(nodes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    NODES_MD.write_text(render_nodes_md(nodes), encoding="utf-8")

    welcome = verdict.get("welcome") or "欢迎来到开源的世界。"
    post_issue_comment(
        issue_num,
        f"🎉 **核验通过！** @{gh_user}，你已正式获得永久编号 **`{node_code}`**，并已自动写入 [创世节点名录墙 NODES.md](https://github.com/{GITHUB_REPO}/blob/main/NODES.md)。\n\n> **0 号节点自动评语**：{welcome}",
    )
    print(f"SUCCESS: Assigned {node_code} to @{gh_user} ({name})")


if __name__ == "__main__":
    main()
