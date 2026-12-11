#!/usr/bin/env python3
"""Slack notifications for pull requests and tags (stdlib only).

Sub-commands:

- ``pr``: one Slack message per pull request. Posted when the PR is opened
  (or leaves draft) and edited in place afterwards: new commits refresh the
  diff stats, a merge or close updates the status, and every tag that ships
  the PR is appended to it. The Slack channel id and message ts live in a
  hidden marker on a single PR comment, so the message is found again
  without any Slack read scope.
- ``tag``: announce a pushed tag against the previous tag of the same kind
  by version (``release-1.14.13`` before ``release-1.14.14``, ``uat-`` before
  ``uat-``): the PRs it adds, a warning for PRs the previous tag had and this
  one lacks (a tag cut from a stale branch rolls them back), and a warning
  when the tag is not on the default branch. Each added PR's message gets the
  tag appended.

Environment: ``SLACK_BOT_TOKEN`` and ``SLACK_CHANNEL`` (an id like C0123, or
a name), optional ``SLACK_RELEASE_CHANNEL`` for tag announcements and
``SLACK_TITLE_TAGS`` such as ``[agentkey][server]``. ``GH_TOKEN`` and
``GITHUB_REPOSITORY`` for the ``gh`` CLI. With no Slack token the message is
printed instead of sent, which is also how to try it locally.

A notification is never worth a red build: every failure is a warning and
the exit code stays 0.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

SLACK_API = "https://slack.com/api/"
MARKER_RE = re.compile(r"<!-- slack-notify (\{.*?\}) -->")
COMMENT_TEXT = "🔔 这个 PR 已同步到 Slack。本评论记录了消息位置，用于后续更新状态，请勿删除。"
MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+)\b")
SQUASH_PR_RE = re.compile(r"\(#(\d+)\)\s*$")
TAG_PREFIX_RE = re.compile(r"^([A-Za-z]+[-_]?)")
SKIP_HEAD_PREFIXES = ("release-please--",)
ENV_LABELS = {"release": "生产", "uat": "UAT ", "dev": "开发", "v": ""}
RELEASE_LIST_LIMIT = 20
DEPLOYED_LIMIT = 6


def warn(msg):
    print(f"::warning::{msg}")


def run(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True)


def gh_json(*args):
    return json.loads(run("gh", *args).stdout or "null")


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def title_tags():
    return os.environ.get("SLACK_TITLE_TAGS", "").strip()


def esc(text):
    """Escape the three characters Slack mrkdwn treats as control."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url, text):
    return f"<{url}|{esc(text)}>"


# ---------------------------------------------------------------- Slack

def slack_call(method, payload, *, retries=2):
    req = urllib.request.Request(
        SLACK_API + method,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["SLACK_BOT_TOKEN"],
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < retries:
                time.sleep(min(int(exc.headers.get("Retry-After", "5") or 5), 30))
                continue
            raise RuntimeError(f"Slack {method}: HTTP {exc.code}") from exc
        if data.get("ok"):
            return data
        raise RuntimeError(f"Slack {method}: {data.get('error', 'unknown error')}")
    raise RuntimeError(f"Slack {method}: rate limited")


def slack_enabled():
    if os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL"):
        return True
    print("SLACK_BOT_TOKEN / SLACK_CHANNEL not set; printing instead of sending.")
    return False


def message(text):
    return {"text": text, "unfurl_links": False, "unfurl_media": False}


def post(channel, text):
    """Post and return (channel_id, ts); postMessage resolves a channel name to its id."""
    data = slack_call("chat.postMessage", {"channel": channel, **message(text)})
    return data["channel"], data["ts"]


def update(channel, ts, text):
    slack_call("chat.update", {"channel": channel, "ts": ts, **message(text)})


# ---------------------------------------------------------------- PR marker

def find_marker(number):
    """Return (comment_id, state) of the PR's marker comment, or (None, None)."""
    comments = gh_json("api", "--paginate", "--slurp", f"repos/{repo()}/issues/{number}/comments")
    for page in comments or []:
        for c in page:
            m = MARKER_RE.search(c.get("body") or "")
            if m:
                try:
                    return c["id"], json.loads(m.group(1))
                except ValueError:
                    return c["id"], None
    return None, None


def marker_body(state):
    return f"{COMMENT_TEXT}\n\n<!-- slack-notify {json.dumps(state, separators=(',', ':'))} -->"


def save_marker(number, comment_id, state):
    body = json.dumps({"body": marker_body(state)})
    if comment_id:
        args = ["api", "-X", "PATCH", f"repos/{repo()}/issues/comments/{comment_id}", "--input", "-"]
    else:
        args = ["api", "-X", "POST", f"repos/{repo()}/issues/{number}/comments", "--input", "-"]
    subprocess.run(["gh", *args], input=body, check=True, capture_output=True, text=True)


# ---------------------------------------------------------------- PR message

def pr_view(number):
    pr = gh_json("api", f"repos/{repo()}/pulls/{number}")
    return {
        "number": pr["number"],
        "title": pr.get("title", ""),
        "url": pr.get("html_url", ""),
        "author": (pr.get("user") or {}).get("login", ""),
        "state": "MERGED" if pr.get("merged_at") else pr.get("state", "open").upper(),
        "draft": bool(pr.get("draft")),
        "base": (pr.get("base") or {}).get("ref", ""),
        "head": (pr.get("head") or {}).get("ref", ""),
        "head_repo": ((pr.get("head") or {}).get("repo") or {}).get("full_name", ""),
        "additions": pr.get("additions", 0),
        "deletions": pr.get("deletions", 0),
        "files": pr.get("changed_files", 0),
        "commits": pr.get("commits", 0),
    }


STATUS = {"OPEN": "🆕", "MERGED": "✅ 已合并 ·", "CLOSED": "⛔ 已关闭 ·"}


def render_pr(pr, deployed=()):
    tags = title_tags()
    head = f"{STATUS.get(pr['state'], '')} *{esc(tags + ' ' if tags else '')}{esc(pr['title'])}*".strip()
    lines = [head]
    who = f" by @{esc(pr['author'])}" if pr["author"] else ""
    lines.append(f"PR: {link(pr['url'], '#' + str(pr['number']))}{who} · `{esc(pr['base'])}` ← `{esc(pr['head'])}`")
    lines.append(f"+{pr['additions']} −{pr['deletions']} · {pr['files']} 个文件 · {pr['commits']} 个提交")
    if deployed:
        lines.append("🚀 已打 tag：" + " · ".join(f"`{esc(t)}`" for t in list(deployed)[-DEPLOYED_LIMIT:]))
    return "\n".join(lines)


def cmd_pr(args):
    number = args.number
    pr = pr_view(number)
    if pr["head_repo"] != repo():
        print("PR from a fork: no secrets, nothing to do.")
        return
    if pr["head"].startswith(SKIP_HEAD_PREFIXES):
        print(f"Skipping automated branch {pr['head']}.")
        return
    comment_id, state = find_marker(number)
    if comment_id is None and (pr["draft"] or pr["state"] != "OPEN"):
        # Drafts announce themselves when they are marked ready; a PR closed
        # before it was ever announced stays quiet.
        print(f"Not announcing: draft={pr['draft']} state={pr['state']}.")
        return
    state = state or {}
    text = render_pr(pr, state.get("deployed", []))
    if not slack_enabled():
        print(text)
        return
    if state.get("channel") and state.get("ts"):
        update(state["channel"], state["ts"], text)
        print(f"Updated {state['channel']}:{state['ts']}")
        return
    state["channel"], state["ts"] = post(os.environ["SLACK_CHANNEL"], text)
    save_marker(number, comment_id, state)
    print(f"Posted {state['channel']}:{state['ts']}")


# ---------------------------------------------------------------- tags

def tag_prefix(tag):
    m = TAG_PREFIX_RE.match(tag)
    return m.group(1) if m else ""


def env_label(prefix):
    key = prefix.rstrip("-_").lower()
    return ENV_LABELS[key] if key in ENV_LABELS else (prefix.rstrip("-_") + " " if key else "")


def previous_tag(tag):
    """The next lower tag of the same kind by version order, or None for the first one.

    Version order, not ancestry: tags here are often cut from a feature
    branch, so the previous release is frequently not an ancestor of the
    next one — and that is exactly the case worth reporting.
    """
    prefix = tag_prefix(tag)
    if not prefix:
        return None
    tags = run("git", "tag", "--list", f"{prefix}*", "--sort=-v:refname").stdout.split()
    if tag not in tags:
        return None
    rest = tags[tags.index(tag) + 1:]
    return rest[0] if rest else None


def pr_numbers(base, target):
    """PR numbers merged into target but not base, oldest first.

    Every commit of the range is read, not only first parents: a tag on a
    feature branch reaches main's merge commits only through second parents.
    """
    log = run("git", "log", "--reverse", "--format=%s", f"{base}..{target}").stdout
    numbers = []
    for line in log.splitlines():
        m = MERGE_PR_RE.search(line) or SQUASH_PR_RE.search(line)
        if m and int(m.group(1)) not in numbers:
            numbers.append(int(m.group(1)))
    return numbers


def branch_pulls(sha):
    """PRs whose head contains the tagged commit — the tag's own unmerged branch."""
    try:
        return [p["number"] for p in gh_json("api", f"repos/{repo()}/commits/{sha}/pulls") or []]
    except (subprocess.CalledProcessError, ValueError):
        return []


def read_pulls(numbers, *, merged_only):
    pulls = []
    for number in numbers:
        try:
            pr = pr_view(number)
        except (subprocess.CalledProcessError, ValueError, KeyError) as exc:
            warn(f"Could not read #{number}: {exc}")
            continue
        if pr["head"].startswith(SKIP_HEAD_PREFIXES):
            continue
        if merged_only and pr["state"] != "MERGED":
            continue
        pulls.append(pr)
    return pulls


def on_default_branch(sha):
    default = os.environ.get("DEFAULT_BRANCH", "main")
    res = run("git", "merge-base", "--is-ancestor", sha, f"origin/{default}", check=False)
    return res.returncode == 0, default


def tag_facts(tag):
    sha = run("git", "rev-parse", f"{tag}^{{commit}}").stdout.strip()
    prev = previous_tag(tag)
    numbers = pr_numbers(prev, tag) if prev else []
    on_main, default = on_default_branch(sha)
    in_prev = prev is not None and run("git", "merge-base", "--is-ancestor", sha, prev, check=False).returncode == 0
    if not in_prev:
        # Commits of a branch tagged before its merge carry no merge subject;
        # name the PR they belong to instead of leaving the announcement empty.
        numbers += [n for n in branch_pulls(sha) if n not in numbers]
    shipped = read_pulls(numbers, merged_only=False)
    dropped = read_pulls(pr_numbers(tag, prev), merged_only=True) if prev else []
    return {"sha": sha, "prev": prev, "shipped": shipped, "dropped": dropped,
            "on_main": on_main, "default": default}


def pr_bullet(pr):
    who = f" · @{esc(pr['author'])}" if pr["author"] else ""
    flag = "" if pr["state"] == "MERGED" else f" _（{'未合并' if pr['state'] == 'OPEN' else '已关闭未合并'}）_"
    return f"• {link(pr['url'], '#' + str(pr['number']) + ' ' + pr['title'])}{who}{flag}"


def bullets(pulls):
    lines = [pr_bullet(pr) for pr in pulls[:RELEASE_LIST_LIMIT]]
    if len(pulls) > RELEASE_LIST_LIMIT:
        lines.append(f"另有 {len(pulls) - RELEASE_LIST_LIMIT} 个，见对比页。")
    return lines


def render_tag(tag, facts, *, server_url):
    tags = title_tags()
    prev, shipped, dropped = facts["prev"], facts["shipped"], facts["dropped"]
    label = env_label(tag_prefix(tag))
    lines = [f"🏷️ *{esc(tags + ' ' if tags else '')}{esc(label)}发版* `{esc(tag)}` · `{facts['sha'][:7]}`"]
    if not facts["on_main"]:
        lines.append(f"⚠️ 这个 tag 不在 `{esc(facts['default'])}` 上，是从分支上打的。")
    if prev is None:
        lines.append(f"这是第一个 `{esc(tag_prefix(tag) or tag)}` tag，没有可对比的上一版。")
    elif shipped:
        lines.append(f"相比上一版 `{esc(prev)}` 新增 {len(shipped)} 个 PR：")
        lines += bullets(shipped)
    else:
        lines.append(f"相比上一版 `{esc(prev)}` 没有新增 PR。")
    if dropped:
        lines.append(f"⚠️ *上一版 `{esc(prev)}` 里有 {len(dropped)} 个 PR 不在这次的 tag 里，部署后会被回退：*")
        lines += bullets(dropped)
    base = f"{server_url}/{repo()}"
    links = [link(f"{base}/compare/{prev}...{tag}", "对比上一版")] if prev else [link(f"{base}/tree/{tag}", "查看代码")]
    links.append(link(f"{base}/actions", "构建与部署"))
    lines.append(" · ".join(links))
    return "\n".join(lines)


def mark_shipped(pr, tag):
    comment_id, state = find_marker(pr["number"])
    if not state or not state.get("ts"):
        return  # announced before this tool existed, or never announced
    deployed = state.setdefault("deployed", [])
    if tag in deployed:
        return
    deployed.append(tag)
    del deployed[:-DEPLOYED_LIMIT]
    save_marker(pr["number"], comment_id, state)
    update(state["channel"], state["ts"], render_pr(pr, deployed))


def cmd_tag(args):
    tag = args.tag
    facts = tag_facts(tag)
    pulls = facts["shipped"]
    text = render_tag(tag, facts, server_url=os.environ.get("GITHUB_SERVER_URL", "https://github.com"))
    if not slack_enabled():
        print(text)
        return
    channel = os.environ.get("SLACK_RELEASE_CHANNEL") or os.environ["SLACK_CHANNEL"]
    print("Tag announcement {}:{} sent".format(*post(channel, text)))
    for pr in pulls:
        try:
            mark_shipped(pr, tag)
        except (subprocess.CalledProcessError, RuntimeError, OSError, ValueError, KeyError) as exc:
            warn(f"Could not mark #{pr['number']} as shipped: {exc}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pr", help="post or refresh a pull request's Slack message")
    p.add_argument("--number", type=int, required=True)
    p.set_defaults(func=cmd_pr)
    p = sub.add_parser("tag", help="announce a pushed tag")
    p.add_argument("--tag", required=True)
    p.set_defaults(func=cmd_tag)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (subprocess.CalledProcessError, RuntimeError, OSError, ValueError, KeyError) as exc:
        detail = getattr(exc, "stderr", "") or ""
        warn(f"Slack notification not sent: {exc} {detail}".strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
