#!/usr/bin/env python3
"""监控停机哨兵（去抖动版）。

相对线上旧版的三处改动
----------------------
1. 默认容忍静默 2 小时 → 4 小时。
   原因：这个仓库的 GitHub 原生 cron 实测被节流到 5~9 小时才兑现一次，
   2 小时的阈值会让哨兵几乎每次跑到都误报。

2. 告警去重：同一告警 24 小时内只发一封邮件。
   实现方式是无状态的——查「上一次 Monitor Watchdog 失败」的时间，
   24 小时内已经报过就只变红、不再发信。不需要任何额外存储或写权限。

3. 「变红」与「发信」解耦：邮件被去重压掉时，退出码依然是 1，
   GitHub 的失败通知仍是第二道信号。

用法（由 workflow 调用）：
    python watchdog.py

环境变量：
    GH_TOKEN               有 actions:read 权限的 token
    GITHUB_REPOSITORY      owner/repo
    SMTP_PASSWORD          SMTP 授权码
    SMTP_SENDER            发件人
    NOTIFICATION_RECIPIENT 收件人
    MAX_SILENCE_HOURS      允许多久没有成功运行（默认 4）
    ALERT_DEDUPE_HOURS     同一告警最短重发间隔（默认 24）
"""

import json
import os
import smtplib
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

BJT = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).parent

WATCHED_WORKFLOW = "YouTube Monitor"     # 被监视的 workflow 名字
SELF_WORKFLOW = "Monitor Watchdog"       # 自己（用于告警去重）

WATCHED_FILE = "youtube-monitor.yml"
SELF_FILE = "watchdog.yml"

DEFAULT_MAX_SILENCE_HOURS = 4.0
DEFAULT_ALERT_DEDUPE_HOURS = 24.0


# ---------------------------------------------------------------------------
# GitHub API
# ---------------------------------------------------------------------------

def gh_api(path: str):
    """调用 GitHub REST API，返回解析后的 JSON。"""
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or ""
    url = f"https://api.github.com{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "youguan-watchdog/2.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def workflow_runs(repo: str, workflow_file: str, limit: int = 50):
    """只拉某一个 workflow 的运行记录（比 /actions/runs 精确，不会被别的 workflow 挤掉）。"""
    data = gh_api(f"/repos/{repo}/actions/workflows/{workflow_file}/runs?per_page={limit}")
    return data.get("workflow_runs") or []


def parse_time(text: str) -> datetime:
    """解析 GitHub 的 ISO 时间。"""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def run_time(run):
    stamp = run.get("created_at") or run.get("run_started_at")
    return parse_time(stamp) if stamp else None


def find_last_success(runs):
    """找出被监视 workflow 最近一次成功运行，返回 (run, datetime)。"""
    newest = None
    for run in runs:
        if run.get("name") != WATCHED_WORKFLOW:
            continue
        if run.get("conclusion") != "success":
            continue
        stamp = run_time(run)
        if stamp is None:
            continue
        if newest is None or stamp > newest[1]:
            newest = (run, stamp)
    return newest if newest else (None, None)


def last_alert(runs):
    """上一次「本哨兵失败」的时间，用来做告警去重。

    当前这次运行还在跑，conclusion 是 null，因此天然不会被算进来。
    """
    newest = None
    for run in runs:
        if run.get("name") != SELF_WORKFLOW:
            continue
        if run.get("conclusion") != "failure":
            continue
        stamp = run_time(run)
        if stamp is None:
            continue
        if newest is None or stamp > newest:
            newest = stamp
    return newest


# ---------------------------------------------------------------------------
# 邮件
# ---------------------------------------------------------------------------

def load_smtp_config():
    """SMTP 的 host/port 从 config.json 读，密码等敏感项从环境变量读。"""
    host, port, use_tls = "smtp.qq.com", 587, True
    config_path = BASE_DIR / "config.json"
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                smtp = (json.load(f) or {}).get("smtp") or {}
            host = smtp.get("host", host)
            port = int(smtp.get("port", port))
            use_tls = smtp.get("use_tls", use_tls)
        except Exception:
            pass
    return {
        "host": host,
        "port": port,
        "use_tls": use_tls,
        "password": os.getenv("SMTP_PASSWORD", ""),
        "sender": os.getenv("SMTP_SENDER", ""),
        "recipient": os.getenv("NOTIFICATION_RECIPIENT", ""),
    }


def send_mail(subject: str, lines: list) -> bool:
    """发一封纯文本 + HTML 的告警邮件。"""
    cfg = load_smtp_config()
    if not (cfg["sender"] and cfg["password"] and cfg["recipient"]):
        print("[!] SMTP 配置不完整，跳过发信")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = cfg["sender"]
    msg["To"] = cfg["recipient"]

    text = subject + "\n\n" + "\n".join(lines)
    html = (
        f"<h2>⚠️ {subject}</h2>"
        + "".join(f"<p>{line}</p>" for line in lines)
        + "<hr><p><small>这封邮件由 youguan 的停机哨兵发出。</small></p>"
    )
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        if cfg["port"] == 465:
            import ssl
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"],
                                      context=ssl.create_default_context(), timeout=30)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=30)
        server.ehlo()
        if cfg["port"] != 465 and cfg["use_tls"]:
            import ssl
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        server.login(cfg["sender"], cfg["password"])
        server.sendmail(cfg["sender"], [cfg["recipient"]], msg.as_string())
        server.quit()
        print(f"[√] 告警邮件已发送 -> {cfg['recipient']}")
        return True
    except Exception as e:
        print(f"[×] 发信失败: {e}")
        return False


# ---------------------------------------------------------------------------
# 主逻辑
# ---------------------------------------------------------------------------

def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def main() -> int:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if not repo:
        print("[×] 缺少 GITHUB_REPOSITORY")
        return 1

    max_silence = _float_env("MAX_SILENCE_HOURS", DEFAULT_MAX_SILENCE_HOURS)
    dedupe = _float_env("ALERT_DEDUPE_HOURS", DEFAULT_ALERT_DEDUPE_HOURS)

    print(f"[i] 仓库: {repo}")
    print(f"[i] 监视对象: {WATCHED_WORKFLOW}")
    print(f"[i] 容忍静默: {max_silence} 小时　告警去重: {dedupe} 小时")

    try:
        runs = workflow_runs(repo, WATCHED_FILE, limit=50)
    except Exception as e:
        print(f"[×] 拉取监控运行记录失败: {e}")
        return 1

    print(f"[i] 拉到 {len(runs)} 条监控运行记录")
    run, last_ok = find_last_success(runs)
    now = datetime.now(timezone.utc)

    if last_ok is None:
        silence = None
        print("[!] 最近 50 条里没有任何一次成功运行")
    else:
        silence = (now - last_ok).total_seconds() / 3600
        print(f"[i] 最近一次成功运行: {last_ok.astimezone(BJT):%Y-%m-%d %H:%M:%S} 北京时间"
              f"（{silence:.1f} 小时前）")

    if silence is not None and silence <= max_silence:
        print(f"[√] 监控正常，静默 {silence:.1f}h <= {max_silence}h")
        return 0

    # ---- 停摆了 ----
    lines = [
        f"监控已经超过 {max_silence:g} 小时没有成功运行。",
        (f"最近一次成功运行: {last_ok.astimezone(BJT):%Y-%m-%d %H:%M:%S} 北京时间"
         f"（{silence:.1f} 小时前）" if last_ok else "最近 50 条记录里没有任何一次成功运行。"),
        "可能原因：",
        "· 外部触发器（cron-job.org / Cloudflare Worker）停摆或 token 失效",
        "· GitHub 原生定时器被节流或丢弃（这个仓库实测会被压到 5~9 小时一跳）",
        "· API Key 全部失去额度",
        "· 有人手动关掉了 workflow",
        "",
        f"去这里看一眼: https://github.com/{repo}/actions",
    ]

    # 去重：24 小时内已经报过，就只变红不发信
    alerted_at = None
    try:
        self_runs = workflow_runs(repo, SELF_FILE, limit=30)
        alerted_at = last_alert(self_runs)
    except Exception as e:
        print(f"[!] 拉取哨兵自身记录失败（按未告警处理）: {e}")

    skip_mail = False
    if alerted_at is not None:
        since = (now - alerted_at).total_seconds() / 3600
        print(f"[i] 上次停摆告警: {alerted_at.astimezone(BJT):%Y-%m-%d %H:%M:%S} 北京时间"
              f"（{since:.1f} 小时前）")
        if since < dedupe:
            skip_mail = True
            print(f"[i] {dedupe:g} 小时内已告警过，本次只变红，不重复发信")

    ok = False
    if skip_mail:
        pass
    else:
        ok = send_mail("[YouTube 监控停摆] 已经很久没有成功运行了", lines)

    # 不管邮件有没有发出去，都要让 workflow 变红：红色是第二道信号，
    # 万一 SMTP 也坏了，GitHub 的失败通知还能兜住。
    print("[×] 监控停摆，退出码 1（让 workflow 变红）"
          + ("" if (ok or skip_mail) else "；注意：告警邮件没发出去，请检查 SMTP 配置"))
    return 1


if __name__ == "__main__":
    sys.exit(main())
