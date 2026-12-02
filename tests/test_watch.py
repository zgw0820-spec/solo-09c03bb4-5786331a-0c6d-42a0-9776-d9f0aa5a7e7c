"""观察轮次端到端实测。

覆盖需求：
  1. 开启记起点、结束记终点（均为当时最后一个已提交日志序号）
  2. 观察中实时查起点之后该设备首条故障；结束固定结论，未见故障显式标注
  3. 原日志滚出最近 64 条后，首条故障仍可查（结论快照）
  4. 只保留最近一轮：观察中不能另开，结束后才能开新一轮
  5. 观察中 / 结束后 kill -9 重启，可接着观察或复查结论
  6. 开启/结束保存失败提示错误并保留此前状态
  7. 观察数据损坏不影响日志录入；磁盘 112 KiB 预算含观察数据
  8. 网页包含观察面板与接口

用法: /tmp/venv/bin/python tests/test_watch.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_e2e as e2e
from test_e2e import Server, check, BUDGET, page


def req(srv, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(srv.url(path), data=data,
                               headers={"Content-Type": "application/json"},
                               method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def post_fault(srv, device, summary):
    return req(srv, "POST", "/faults", {"device": device, "summary": summary})


def get_watch(srv):
    return req(srv, "GET", "/watch")


def start_watch(srv, device):
    return req(srv, "POST", "/watch/start", {"device": device})


def end_watch(srv):
    return req(srv, "POST", "/watch/end")


def t_full_round_and_fixed_conclusion():
    print("[W1] 完整轮次：起点/终点序号、首条故障、结束后固定结论")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        check(get_watch(srv) == (200, {"state": "idle"}), "无轮次时 state=idle")
        # 先有该设备的旧故障：开启观察不应追溯起点之前的记录
        post_fault(srv, "SW-A", "旧故障-不应计入")          # seq 1
        post_fault(srv, "SW-B", "别的设备")                  # seq 2
        st, j = start_watch(srv, "  SW-A  ")                # 带空白，服务端 strip
        check(st == 200, "开启观察 200")
        check(j["watch"]["state"] == "active"
              and j["watch"]["device"] == "SW-A", "开启后状态=观察中，设备号已 trim")
        check(j["watch"]["start_seq"] == 2, "起点序号=开启时最后已提交序号 2")

        st, j = start_watch(srv, "SW-X")
        check(st == 409, "观察中另开新一轮被拒 409")
        check(get_watch(srv)[1]["state"] == "active", "拒绝后仍是原观察轮次")

        st, j = get_watch(srv)
        check(j["first_fault"] is None, "起点之后暂无该设备故障")

        post_fault(srv, "SW-C", "无关设备")                  # seq 3
        post_fault(srv, "SW-A", "首条目标故障")              # seq 4
        post_fault(srv, "SW-A", "第二条目标故障")            # seq 5
        post_fault(srv, "SW-A", "第三条目标故障")            # seq 6
        j = get_watch(srv)[1]
        check(j["last_seq"] == 6, "观察中 last_seq 跟随已提交序号=6")
        check(j["first_fault"]["seq"] == 4
              and j["first_fault"]["summary"] == "首条目标故障",
              "观察中实时查到起点之后首条故障=seq4 及其摘要")

        st, j = end_watch(srv)
        check(st == 200 and j["watch"]["state"] == "finished", "结束轮次 200")
        w = j["watch"]
        check(w["start_seq"] == 2 and w["end_seq"] == 6, "起止序号=[2,6]")
        check(w["result"]["seq"] == 4
              and w["result"]["summary"] == "首条目标故障",
              "固定结论=区间内首条故障 seq4+摘要")

        # 结束后再录入：结论不变（只看截至终点的日志）
        post_fault(srv, "SW-A", "结束后的新故障")            # seq 7
        post_fault(srv, "SW-A", "结束后的新故障2")           # seq 8
        w = get_watch(srv)[1]
        check(w["state"] == "finished" and w["end_seq"] == 6,
              "结束后录入不改变终点序号")
        check(w["result"]["seq"] == 4 and w["result"]["summary"] == "首条目标故障",
              "结束后录入不改变固定结论")

        st, _ = end_watch(srv)
        check(st == 409, "已结束再结束返回 409")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_no_fault():
    print("[W2] 未见故障：结论为空，网页文案含「未见故障」")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        post_fault(srv, "SW-A", "只有它一条")                # seq 1
        st, j = start_watch(srv, "SW-Z")                     # 观察另一台设备
        check(st == 200 and j["watch"]["start_seq"] == 1, "起点=1")
        post_fault(srv, "SW-A", "还是别的设备")              # seq 2
        st, j = end_watch(srv)
        check(st == 200, "结束 200")
        check(j["watch"]["end_seq"] == 2, "终点=2")
        check(j["watch"]["result"] is None, "区间内无该设备故障 → result=null")
        with urllib.request.urlopen(srv.url("/"), timeout=5) as r:
            html = r.read().decode("utf-8")
        check(r.status == 200 and "未见故障" in html
              and "/watch/start" in html and "/watch/end" in html,
              "网页含观察面板、未见故障文案与观察接口")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_survives_log_overwrite():
    print("[W3] 日志滚出最近 64 条后首条故障仍可查（结论快照）")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        start_watch(srv, "SW-TARGET")
        st, j = post_fault(srv, "SW-TARGET", "观察期首条故障")
        first = j["seq"]
        post_fault(srv, "SW-OTHER", "噪音")
        end_watch(srv)
        # 大量写入把首条故障的槽位覆盖（远超 64 条窗口）
        for i in range(80):
            post_fault(srv, f"SW-X{i % 5}", f"覆盖用故障{i}")
        p = page(srv, 0)
        check(first not in [e["seq"] for e in p["entries"]],
              f"seq{first} 已滚出最近 64 条窗口")
        w = get_watch(srv)[1]
        check(w["state"] == "finished"
              and w["result"]["seq"] == first
              and w["result"]["summary"] == "观察期首条故障",
              "原日志被覆盖后，固定结论（序号+摘要）仍可查")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_only_latest_round_kept():
    print("[W4] 只保留最近一轮：结束后开新一轮，旧结论被覆盖")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        start_watch(srv, "SW-OLD")
        post_fault(srv, "SW-OLD", "第一轮故障")
        end_watch(srv)
        w1 = get_watch(srv)[1]
        check(w1["result"] is not None and w1["device"] == "SW-OLD",
              "第一轮结论存在")
        post_fault(srv, "SW-NEW", "新一轮基线")
        st, j = start_watch(srv, "SW-NEW")
        check(st == 200 and j["watch"]["state"] == "active"
              and j["watch"]["device"] == "SW-NEW", "结束后可开启新一轮")
        check("result" not in j["watch"], "新轮进行中不带旧结论")
        end_watch(srv)
        w2 = get_watch(srv)[1]
        check(w2["device"] == "SW-NEW" and w2["result"] is None,
              "网页只留最近一轮，旧结论已覆盖")
        check(not os.path.exists(os.path.join(d, "watch.tmp")),
              "提交后无临时文件残留")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_restart_mid_watch():
    print("[W5] 观察中 kill -9 重启：接着观察并正常结束")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(5):
            post_fault(srv, "SW-R", f"重启前故障{i}")
        st, _ = start_watch(srv, "SW-R")
        check(st == 200, "开启观察")
        post_fault(srv, "SW-R", "观察期故障A")               # seq 6
        srv.kill9()
        time.sleep(0.2)
        srv = Server(d)
        w = get_watch(srv)[1]
        check(w["state"] == "active" and w["device"] == "SW-R"
              and w["start_seq"] == 5, "重启后轮次仍为观察中，起点序号保留")
        check(w["first_fault"]["seq"] == 6
              and w["first_fault"]["summary"] == "观察期故障A",
              "重启后仍能实时查到首条故障")
        st, _ = start_watch(srv, "SW-OTHER")
        check(st == 409, "重启后观察中依旧不能另开")
        post_fault(srv, "SW-R", "观察期故障B")               # seq 7
        st, j = end_watch(srv)
        check(st == 200 and j["watch"]["end_seq"] == 7
              and j["watch"]["result"]["seq"] == 6,
              "重启后可结束，终点=7，结论仍为首条 seq6")
        srv.kill9()
        time.sleep(0.2)
        srv = Server(d)
        w = get_watch(srv)[1]
        check(w["state"] == "finished" and w["result"]["seq"] == 6
              and w["start_seq"] == 5 and w["end_seq"] == 7,
              "结束后再重启：结论与起止序号可复查")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_save_failure_keeps_state():
    print("[W6] 开启/结束保存失败：报错并保留此前状态")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        # --- 开启失败：把 watch.dat 占成目录，rename 必失败 ---
        os.mkdir(os.path.join(d, "watch.dat"))
        st, j = start_watch(srv, "SW-F")
        check(st == 500 and "保留此前状态" in j["error"],
              "开启保存失败返回 500 且提示保留状态")
        check(get_watch(srv)[1] == {"state": "idle"},
              "失败后内存状态仍是未开启")
        os.rmdir(os.path.join(d, "watch.dat"))
        st, j = start_watch(srv, "SW-F")
        check(st == 200 and j["watch"]["state"] == "active",
              "故障排除后可正常开启，状态未被破坏")

        # --- 结束失败：同样让 rename 落不下去 ---
        post_fault(srv, "SW-F", "观察期故障")
        os.unlink(os.path.join(d, "watch.dat"))
        os.mkdir(os.path.join(d, "watch.dat"))
        st, j = end_watch(srv)
        check(st == 500 and "保留此前状态" in j["error"],
              "结束保存失败返回 500 且提示保留状态")
        check(get_watch(srv)[1]["state"] == "active",
              "失败后轮次仍为观察中，可重试")
        os.rmdir(os.path.join(d, "watch.dat"))
        st, j = end_watch(srv)
        check(st == 200 and j["watch"]["state"] == "finished"
              and j["watch"]["result"]["summary"] == "观察期故障",
              "重试结束成功，结论完整")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_corrupt_watch_does_not_break_log():
    print("[W7] 观察数据损坏：观察接口报错，日志录入/续读不受影响")
    d = tempfile.mkdtemp()
    srv = Server(d)
    post_fault(srv, "SW-K", "故障1")
    start_watch(srv, "SW-K")
    srv.stop()
    with open(os.path.join(d, "watch.dat"), "wb") as f:
        f.write(b"\xff" * 40)
    srv = Server(d)
    try:
        st, j = get_watch(srv)
        check(st == 500 and "损坏" in j["detail"], "损坏的观察数据返回 500 而非静默错读")
        st, j = post_fault(srv, "SW-K", "故障2")
        check(st == 200 and j["seq"] == 2, "观察数据损坏不影响日志录入与编号")
        check(page(srv, 0)["window"] == [1, 2], "日志续读照常工作")
        st, j = start_watch(srv, "SW-K2")
        check(st == 200 and j["watch"]["state"] == "active",
              "损坏后开启新一轮整体覆盖坏文件，观察功能自愈")
        check(get_watch(srv)[1]["start_seq"] == 2, "新一轮起点=当前最后已提交序号 2")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_disk_budget_with_watch():
    print("[W8] 磁盘预算：观察数据计入 112 KiB 上限")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(200):
            post_fault(srv, f"SW-{i % 7}", "x" * 500)
        start_watch(srv, "SW-BUDGET")
        post_fault(srv, "SW-BUDGET", "预算验证故障，摘要故意写长一点" * 10)
        end_watch(srv)
        st = srv.get("/stats")
        check("watch.dat" in st["files"], "/stats 列出观察数据文件")
        check(st["total_bytes"] <= BUDGET,
              f"含观察数据文件字节合计 {st['total_bytes']} ≤ {BUDGET}")
        check(st["total_disk_bytes"] <= BUDGET,
              f"含观察数据磁盘块合计 {st['total_disk_bytes']} ≤ {BUDGET}")
        check(st["within_budget"] is True, "within_budget=true")
        check(not os.path.exists(os.path.join(d, "watch.tmp")),
              "无临时文件残留，临时占用仅提交瞬间存在")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_empty_device_rejected():
    print("[W9] 空设备号开启观察被拒")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        st, j = start_watch(srv, "   ")
        check(st == 422 and "设备号" in j["error"], "空白设备号 422")
        check(get_watch(srv)[1] == {"state": "idle"}, "拒绝后仍为未开启")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    for fn in (t_full_round_and_fixed_conclusion, t_no_fault,
               t_survives_log_overwrite, t_only_latest_round_kept,
               t_restart_mid_watch, t_save_failure_keeps_state,
               t_corrupt_watch_does_not_break_log, t_disk_budget_with_watch,
               t_empty_device_rejected):
        fn()
    print(f"\n观察轮次全部通过：{e2e._passed} 项检查")
