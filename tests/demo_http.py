"""对已运行的服务跑一遍真实 HTTP 流程演示（标准库实现，无需 requests）。

用法：python tests/demo_http.py http://127.0.0.1:5000
"""

import http.cookiejar
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000"

cj = http.cookiejar.CookieJar()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(cj), NoRedirect
)


def get(path):
    with opener.open(BASE + path) as resp:
        return resp.status, resp.read().decode()


def post(path, data):
    body = urllib.parse.urlencode(data).encode()
    try:
        with opener.open(BASE + path, body) as resp:
            return resp.status, resp.headers.get("Location"), resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Location"), exc.read().decode()


def sid_of(location):
    return int(location.rstrip("/").split("/")[-1])


def field(page, name):
    pattern = re.compile(
        r'name="%s"[^>]*\n\s*value="([0-9]+)"' % name
    )
    match = pattern.search(page)
    return match.group(1) if match else None


def api(session_id):
    return json.loads(get(f"/api/sessions/{session_id}")[1])


def main():
    print("== 正常对时：针 3 / 下一次 5 → 目标 6，限额 8，省响方案 ==")
    status, location, _ = post("/sessions", {
        "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
        "strategy": "min_strikes",
    })
    sid = sid_of(location)
    data = api(sid)
    print("  计划步数", len(data["steps"]),
          [(s["action_label"], s["hours"], s["planned_strikes"]) for s in data["steps"]])
    step = 0
    while True:
        _, page = get(f"/sessions/{sid}")
        values = [field(page, "actual_hand"), field(page, "actual_next"),
                  field(page, "actual_strikes")]
        if not values[0]:
            break
        step += 1
        post(f"/sessions/{sid}/confirm", {
            "actual_hand": values[0], "actual_next": values[1],
            "actual_strikes": values[2],
        })
    data = api(sid)
    print(f"  回填 {step} 步后：状态 {data['status']}，针 {data['hand']}，"
          f"下一次 {data['next_strike']}，已放响 {data['used']} 轮，"
          f"对齐 {data['aligned']}")

    print("== 异常续排：针 3 / 下一次 5 → 目标 6，限额 8；第一步只拨到 4 点、"
          "下一次 6、放响 1 轮 ==")
    status, location, _ = post("/sessions", {
        "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
        "strategy": "min_strikes",
    })
    sid2 = sid_of(location)
    post(f"/sessions/{sid2}/confirm", {
        "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
    })
    data = api(sid2)
    print(f"  修订 v{data['revision']}，已放响 {data['used']}，剩余 {data['remaining']}，"
          f"新步骤 {[(s['action_label'], s['hours'], s['planned_strikes']) for s in data['steps']]}")
    print(f"  旧步骤 {len(data['history'])} 条，其中已收起 "
          f"{sum(1 for s in data['history'] if s['status'] == 'superseded')} 条")
    while True:
        _, page = get(f"/sessions/{sid2}")
        values = [field(page, "actual_hand"), field(page, "actual_next"),
                  field(page, "actual_strikes")]
        if not values[0]:
            break
        post(f"/sessions/{sid2}/confirm", {
            "actual_hand": values[0], "actual_next": values[1],
            "actual_strikes": values[2],
        })
    data = api(sid2)
    print(f"  续排完成：状态 {data['status']}，针 {data['hand']}，"
          f"下一次 {data['next_strike']}，已放响 {data['used']}")

    print("== 建单即无解：限额不足 ==")
    status, location, _ = post("/sessions", {
        "hand": 1, "next_strike": 1, "target": 2, "limit": 0,
        "strategy": "min_strikes",
    })
    sid3 = sid_of(location)
    data = api(sid3)
    print(f"  状态 {data['status']}，原因：{data['stop_reason']}")

    print("== 异常后额度耗尽：停工 ==")
    status, location, _ = post("/sessions", {
        "hand": 9, "next_strike": 10, "target": 12, "limit": 3,
        "strategy": "min_strikes",
    })
    sid4 = sid_of(location)
    post(f"/sessions/{sid4}/confirm", {
        "actual_hand": 11, "actual_next": 10, "actual_strikes": 3,
    })
    data = api(sid4)
    print(f"  状态 {data['status']}，已放响 {data['used']}，原因：{data['stop_reason']}")

    print("== 省脱方案 ==")
    status, location, _ = post("/sessions", {
        "hand": 3, "next_strike": 5, "target": 6, "limit": 14,
        "strategy": "min_disengage",
    })
    sid5 = sid_of(location)
    data = api(sid5)
    print(f"  步骤 {[(s['action_label'], s['hours'], s['planned_strikes']) for s in data['steps']]}，"
          f"计划放响 {sum(s['planned_strikes'] for s in data['steps'])} 轮")


if __name__ == "__main__":
    main()
