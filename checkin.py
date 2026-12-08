#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 每日签到 · 云端执行版 v1.2.0

原理：签到本质是一次带登录令牌的 HTTP 请求。本脚本跑在 GitHub Actions 的
服务器上，每天定时用仓库 Secret 里的令牌领取当日积分（默认 100 分），
因此不需要打开电脑，也不需要每天登录 WorkBuddy 客户端。

环境变量（GitHub Actions 通过 Secrets / Variables 注入）：
  WORKBUDDY_TOKEN    必需。WorkBuddy 客户端 accessToken（只进 Secret）
  WORKBUDDY_DOMAIN   可选。默认 www.workbuddy.cn
  WECOM_WEBHOOK      可选。企业微信群机器人 webhook，用于结果播报
  NOTIFY_ON          可选。failure（默认，仅失败播报）/ always / never
  TRAVEL_ENABLED     可选。1（默认，顺带处理猫猫旅行）/ 0（只签到）
  CHECK_ONLY         可选。1 = 只查状态不领取
  EXPECT_POINTS      可选。默认 100，到账分值不同会在日志里标记异常
  CHECKIN_REPORT     可选。报告落盘路径，供 Actions 上传 artifact

命令参数：
  --check-only        只查询签到状态，不领取
  --no-travel         跳过猫猫旅行
  --json              只输出机器可读 JSON
  --self-test         内置模拟服务自测，不需要令牌、不联网
  --help

零第三方依赖，纯标准库。
日志与报告不打印令牌明文，只打印脱敏形态与到期时间。
退出码：0 成功（含今日已签到）/ 1 失败。
"""

import base64
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request

VERSION = "1.2.0"

STATUS_PATH = "/billing/meter/checkin-activity-status"
CHECKIN_PATH = "/billing/meter/daily-checkin"

TRAVEL_BASE = os.environ.get("WORKBUDDY_TRAVEL_BASE", "").strip() or "https://www.workbuddy.cn"
TRAVEL_STATUS_PATH = "/activity/growth/buddy/travel/status"
TRAVEL_CONFIG_PATH = "/activity/growth/buddy/travel/config"
TRAVEL_CLAIM_PATH = "/activity/growth/buddy/travel/claim"
TRAVEL_DEPART_PATH = "/activity/growth/buddy/travel/depart"

HTTP_TIMEOUT = float(os.environ.get("WORKBUDDY_TIMEOUT", "20"))
MAX_RETRY = 2
RETRY_STATUS = {429, 500, 502, 503, 504}


# ---------------- 基础工具 ----------------

def mask(token):
    if not token:
        return "<empty>"
    if len(token) <= 12:
        return "*" * len(token)
    return token[:6] + "..." + token[-4:]


def jwt_exp(token):
    """从 JWT 取 exp（秒级时间戳）；非 JWT 返回 None。不校验签名。"""
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        data = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
        exp = data.get("exp")
        return int(exp) if exp else None
    except Exception:  # noqa: BLE001
        return None


def api_call(base, path, token, payload=None, method="POST", retries=MAX_RETRY,
             retry_note=None):
    """带退避重试的接口调用。仅 429/5xx/网络错误重试，4xx 直接返回。"""
    url = base + path
    data = None if (method == "GET" and payload is None) else json.dumps(
        payload if payload is not None else {}).encode("utf-8")
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer %s" % token)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "WorkBuddy-Cloud-Checkin/%s" % VERSION)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                body = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(body)
                except json.JSONDecodeError:
                    return resp.status, {"raw": body}
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace")
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = {"raw": body}
            except Exception:  # noqa: BLE001
                parsed = {"raw": ""}
            if exc.code not in RETRY_STATUS or attempt >= retries:
                return exc.code, parsed
            last = "HTTP %s" % exc.code
            wait = min(2 ** attempt, 8)
            if retry_note is not None:
                retry_note.append("HTTP %s，%ss 后重试" % (exc.code, wait))
            time.sleep(wait)
        except urllib.error.URLError as exc:
            if attempt >= retries:
                return 0, {"error": "网络错误: %s" % (exc.reason,)}
            last = "网络错误: %s" % (exc.reason,)
            wait = min(2 ** attempt, 8)
            if retry_note is not None:
                retry_note.append("网络错误，%ss 后重试" % wait)
            time.sleep(wait)
        except Exception as exc:  # noqa: BLE001
            return 0, {"error": "异常: %s" % exc}
    return 0, {"error": last or "未知错误"}


def pick_balance(body):
    if not isinstance(body, dict):
        return None
    for node in (body, body.get("data"), body.get("result")):
        if isinstance(node, dict):
            for key in ("total_credits", "balance", "total_credit", "points_balance",
                        "credit_balance", "credits"):
                val = node.get(key)
                if isinstance(val, (int, float)):
                    return val
    return None


# ---------------- 签到 ----------------

def do_checkin(base, token, check_only=False, retry_note=None):
    res = {"status": "error", "action": None, "points": None,
           "balance": None, "msg": "", "detail": {}}

    st_code, st_body = api_call(base, STATUS_PATH, token, retry_note=retry_note)
    res["detail"]["status_http"] = st_code
    res["balance"] = pick_balance(st_body)

    if st_code in (401, 403):
        res.update(status="error", action="auth_failed",
                   msg="令牌已失效（HTTP %s），请重新运行 scripts/get_token.py --show "
                       "并把新令牌更新到 WORKBUDDY_TOKEN 这个 Secret" % st_code)
        return res
    if st_code != 200:
        detail = (st_body.get("error") or st_body.get("msg") or st_body.get("raw") or "")
        res.update(status="error", action="http_error",
                   msg="状态查询失败（HTTP %s）%s"
                       % (st_code, ("：" + str(detail)[:120]) if detail else ""))
        return res

    signed = False
    if isinstance(st_body, dict):
        if st_body.get("today_checked_in") is True:
            signed = True
        elif isinstance(st_body.get("data"), dict) and \
                st_body["data"].get("today_checked_in") is True:
            signed = True
        elif str(st_body.get("code")) == "10001":
            signed = True

    if check_only:
        res.update(status="ok", action="check_only",
                   msg="状态查询成功（%s，未执行领取）" % ("今日已签到" if signed else "今日未签到"))
        res["detail"]["today_signed"] = signed
        return res

    if signed:
        res.update(status="ok", action="skip_already_signed", msg="今日已签到，无需重复领取")
        return res

    ck_code, ck_body = api_call(base, CHECKIN_PATH, token, retry_note=retry_note)
    res["detail"]["checkin_http"] = ck_code
    if not isinstance(ck_body, dict):
        res.update(status="error", msg="领取接口返回非 JSON 内容")
        return res

    code = str(ck_body.get("code", ""))
    msg = ck_body.get("msg") or ck_body.get("message") or ""
    data = ck_body.get("data") if isinstance(ck_body.get("data"), dict) else {}

    if code == "10001" or "已签到" in msg:
        res.update(status="ok", action="skip_already_signed",
                   msg="今日已签到（接口返回 code=%s）" % (code or "10001"))
        return res

    if 200 <= ck_code < 300 and code in ("", "0", "200"):
        credit = (ck_body.get("credit") or data.get("credit") or data.get("daily_credit"))
        streak = ck_body.get("streak_days") or data.get("streak_days")
        bal = pick_balance(ck_body)
        if bal is not None:
            res["balance"] = bal
        res.update(status="ok", action="clicked", points=credit,
                   msg="签到成功" + (("，+%s 积分" % credit) if credit else ""))
        if streak:
            res["detail"]["streak_days"] = streak
            res["msg"] += "，连续第 %s 天" % streak
        # 没拿到分值回报时，复查一次状态，避免把「接口受理」误判成「已到账」
        if credit is None:
            v_code, v_body = api_call(base, STATUS_PATH, token, retries=1)
            verified = False
            if isinstance(v_body, dict):
                verified = (v_body.get("today_checked_in") is True
                            or (isinstance(v_body.get("data"), dict)
                                and v_body["data"].get("today_checked_in") is True))
            res["detail"]["verified_after_claim"] = verified
            if not verified:
                res.update(status="error", action="unverified",
                           msg="领取接口返回成功，但复查仍是未签到（HTTP %s），按失败处理" % v_code)
                return res
        return res

    res.update(status="error", msg=msg or "HTTP %s（业务码 %s）" % (ck_code, code or "空"))
    return res


# ---------------- 猫猫旅行 ----------------

def travel_get(token, path):
    st, body = api_call(TRAVEL_BASE, path, token, method="GET", retries=1)
    if st == 200 and isinstance(body, dict) and body.get("code") == 0:
        return body.get("data")
    return None


def travel_auto(token):
    log = []
    status = travel_get(token, TRAVEL_STATUS_PATH)
    if status is None:
        return {"available": False, "log": ["查询旅行状态失败，已跳过"], "state": None}

    if status.get("state") == "arrived":
        st, body = api_call(TRAVEL_BASE, TRAVEL_CLAIM_PATH, token, payload={}, retries=1)
        if st == 200 and isinstance(body, dict) and body.get("code") == 0:
            credit = (body.get("data") or {}).get("reward_credit")
            log.append("领取旅行积分 +%s" % credit)
            status = travel_get(token, TRAVEL_STATUS_PATH) or status
        else:
            log.append("领取旅行积分失败")

    if status.get("daily_limit_reached"):
        log.append("今日派遣次数已用完")
    elif status.get("state") in (None, "", "idle"):
        cfg = travel_get(token, TRAVEL_CONFIG_PATH) or {}
        ids = [loc.get("id") for loc in (cfg.get("locations") or []) if loc.get("id") is not None]
        if ids:
            loc = random.choice(ids)
            st, body = api_call(TRAVEL_BASE, TRAVEL_DEPART_PATH, token,
                                payload={"location_id": loc}, retries=1)
            if st == 200 and isinstance(body, dict) and body.get("code") == 0:
                name = ((body.get("data") or {}).get("location") or {}).get("name")
                log.append("已派出 Buddy 前往【%s】" % (name or loc))
            else:
                log.append("派遣失败")
        else:
            log.append("未取到地点列表，跳过派遣")
    else:
        log.append("Buddy 正在旅行中")
    return {"available": True, "log": log, "state": (status or {}).get("state")}


# ---------------- 播报 ----------------

def notify(summary, failed):
    hook = os.environ.get("WECOM_WEBHOOK", "").strip()
    mode = os.environ.get("NOTIFY_ON", "failure").strip().lower()
    if not hook:
        return
    if mode == "never" or (mode == "failure" and not failed):
        return
    payload = {"msgtype": "text", "text": {"content": summary}}
    try:
        req = urllib.request.Request(hook, data=json.dumps(payload).encode("utf-8"),
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:  # noqa: BLE001
        pass  # 播报失败不影响签到结论


# ---------------- 自测（不需要令牌） ----------------

def self_test():
    """起本地模拟服务，验证成功 / 已签到 / 401 / 5xx 重试四条路径。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"mode": "normal", "status_hits": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静音
            return

        def _send(self, code, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            path = self.path
            mode = state["mode"]
            if mode == "auth":
                return self._send(401, {"code": 401, "msg": "unauthorized"})
            if path.endswith(STATUS_PATH):
                state["status_hits"] += 1
                if mode == "flaky" and state["status_hits"] <= 1:
                    return self._send(503, {"msg": "temporarily unavailable"})
                return self._send(200, {"code": 0, "data": {
                    "today_checked_in": mode == "signed", "total_credits": 4321}})
            if path.endswith(CHECKIN_PATH):
                if mode == "signed":
                    return self._send(200, {"code": 10001, "msg": "今日已签到"})
                if mode == "ghost":
                    return self._send(200, {"code": 0, "msg": "ok", "data": {}})
                return self._send(200, {"code": 0, "msg": "ok", "data": {
                    "credit": 100, "streak_days": 7, "total_credits": 4421}})
            return self._send(404, {"msg": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = "http://127.0.0.1:%d/v2" % srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    results = []

    def run(name, mode, expect_status, expect_action, expect_points=None):
        state["mode"] = mode
        state["status_hits"] = 0
        note = []
        res = do_checkin(base, "self-test-token", retry_note=note)
        ok = (res["status"] == expect_status
              and res["action"] == expect_action
              and (expect_points is None or res.get("points") == expect_points))
        results.append((name, ok, res))
        print("  %s %-22s status=%-5s action=%-18s points=%s%s" % (
            "PASS" if ok else "FAIL", name, res["status"], res["action"],
            res.get("points"), ("  [%s]" % "；".join(note)) if note else ""))

    print("WorkBuddy 签到脚本自测 v%s（本地模拟服务，不联网、不消耗令牌）" % VERSION)
    run("首次签到成功", "normal", "ok", "clicked", 100)
    run("今日已签到跳过", "signed", "ok", "skip_already_signed")
    run("令牌失效 401", "auth", "error", "auth_failed")
    run("503 重试后成功", "flaky", "ok", "clicked", 100)
    run("受理但未到账按失败", "ghost", "error", "unverified")

    srv.shutdown()
    failed = [item for item in results if not item[1]]
    print("\n结果：%d/%d 通过" % (len(results) - len(failed), len(results)))
    for name, _, res in failed:
        print("  失败项 %s：%s" % (name, res.get("msg")))
    return 1 if failed else 0


# ---------------- 主流程 ----------------

def write_report(path, text):
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:  # noqa: BLE001
        pass


def main():
    # Windows 控制台默认 GBK，中文与表情符号会抛 UnicodeEncodeError；CI 为 UTF-8，不受影响
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    args = sys.argv[1:]
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    if "--self-test" in args:
        return self_test()

    as_json = "--json" in args
    check_only = "--check-only" in args or os.environ.get("CHECK_ONLY", "0").strip() == "1"
    no_travel = "--no-travel" in args

    token = os.environ.get("WORKBUDDY_TOKEN", "").strip()
    domain = os.environ.get("WORKBUDDY_DOMAIN", "").strip() or "www.workbuddy.cn"
    travel_on = os.environ.get("TRAVEL_ENABLED", "1").strip() != "0" and not no_travel
    expect_points = os.environ.get("EXPECT_POINTS", "100").strip() or "100"

    if not token:
        msg = ("未读到 WORKBUDDY_TOKEN。请在仓库 Settings → Secrets and variables → "
               "Actions 新增名为 WORKBUDDY_TOKEN 的 Secret（fork 的仓库不继承 Secret）")
        if as_json:
            print(json.dumps({"status": "error", "msg": msg}, ensure_ascii=False))
        else:
            print("❌ " + msg)
        return 1

    lines = []
    exp = jwt_exp(token)
    if exp:
        left_days = (exp - time.time()) / 86400.0
        exp_local = time.strftime("%Y-%m-%d %H:%M", time.gmtime(exp + 8 * 3600))
        lines.append("令牌到期（北京时间）：%s，剩余 %.1f 天" % (exp_local, left_days))
        if left_days <= 0:
            lines.append("❌ 令牌已过期，请重新从 WorkBuddy 客户端导出并更新 Secret")
            report = "\n".join(lines)
            print(report)
            notify("WorkBuddy 签到失败：令牌已过期", True)
            return 1
        if left_days <= 5:
            lines.append("⚠️ 令牌 5 天内过期，请尽快更新 Secret")
    lines.append("令牌：%s" % mask(token))

    base = os.environ.get("WORKBUDDY_BASE_URL", "").strip() or ("https://%s/v2" % domain)
    retry_note = []
    res = do_checkin(base, token, check_only=check_only, retry_note=retry_note)

    icon = "✅" if res["status"] == "ok" else "❌"
    lines.append("%s %s：%s" % (icon, "状态" if check_only else "签到", res.get("msg") or "未知"))
    if res.get("balance") is not None:
        lines.append("当前积分余额：%s" % res["balance"])
    if res.get("points") is not None and str(res["points"]) != expect_points:
        lines.append("⚠️ 本次到账 %s 分，与预期的 %s 分不同（活动规则可能调整，请核对）"
                     % (res["points"], expect_points))
    if retry_note:
        lines.append("重试记录：" + "；".join(retry_note))

    if travel_on and res.get("action") != "auth_failed":
        if check_only:
            status = travel_get(token, TRAVEL_STATUS_PATH)
            if isinstance(status, dict):
                lines.append("猫猫旅行：%s（只读，未派遣）" % (status.get("state") or "未知"))
        else:
            travel = travel_auto(token)
            if travel.get("available"):
                lines.append("猫猫旅行：" + "；".join(travel.get("log") or []))

    report = "\n".join(lines)
    report_path = os.environ.get("CHECKIN_REPORT", "").strip()
    if report_path:
        write_report(report_path, report + "\n")

    if as_json:
        res["report"] = report
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(report)

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        try:
            with open(summary_file, "a", encoding="utf-8") as fh:
                fh.write("### WorkBuddy 每日签到\n\n```\n%s\n```\n" % report)
        except Exception:  # noqa: BLE001
            pass

    if res["status"] != "ok":
        if not check_only:
            notify("WorkBuddy 签到失败：%s" % res.get("msg"), True)
        return 1
    if not check_only:
        notify("WorkBuddy 签到完成：%s" % res.get("msg"), False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
