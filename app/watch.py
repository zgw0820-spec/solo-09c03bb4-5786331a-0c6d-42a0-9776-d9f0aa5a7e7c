"""观察轮次的崩溃安全存储（单进程，与 LogStore 同一目录）。

业务规则
--------
* 网关只保留最近一轮观察：进行中不能另开，结束后才能开新一轮；
  新一轮保存时整体覆盖旧的 watch.dat。
* 开启时记下当时最后一个已提交日志序号 start_seq；结束时记下 end_seq，
  并只在 (start_seq, end_seq] 区间内找该设备首条故障，结论随轮次固定。
* 首条故障的序号与摘要在结束瞬间快照进 watch.dat，因此原日志槽位
  被后续记录覆盖（滚出最近 64 条）后，网页仍能查到该结论。
* 未见故障时 result 为空，网页显示「未见故障」。

崩溃安全（与 logstore 同一协议）
--------------------------------
写 watch.tmp -> fsync -> rename 覆盖 watch.dat -> fsync 目录。
rename 原子，崩溃后只能恢复到本轮保存前或保存后的完整状态；
记录整体带 CRC32，损坏即报错而不是静默读错。

磁盘占用
--------
watch.dat 上限约 2.1 KiB（设备号/摘要各 ≤1024 B 加固定头），
watch.tmp 仅提交瞬间存在；各占 1 个 4 KiB 块，与日志文件合计
最坏约 21 块 = 86016 B，低于 112 KiB（114688 B）预算。
"""

import os
import struct
import threading
import zlib

WATCH_FILE = "watch.dat"
WATCH_TMP = "watch.tmp"

_WATCH_MAGIC = 0x5741          # 'WA'
_STATE_ACTIVE = 1
_STATE_FINISHED = 2
_MAX_DEVICE_BYTES = 1024       # 与日志单字段上限对齐

# magic, state, start_seq, end_seq, dev_len, result_seq, sum_len
_HEAD = struct.Struct("<H H Q Q H Q H")
_CRC = struct.Struct("<I")


class WatchError(Exception):
    """轮次持久化失败或数据损坏。"""


class WatchConflict(WatchError):
    """轮次状态冲突（已在观察中 / 没有进行中的轮次）。"""


class WatchStore:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        self._lock = threading.Lock()
        self._path = os.path.join(self.dir, WATCH_FILE)
        self._tmp = os.path.join(self.dir, WATCH_TMP)
        # 清理上次提交中途残留的临时文件
        try:
            os.unlink(self._tmp)
        except FileNotFoundError:
            pass
        self._state = None
        self._load_error = None
        try:
            self._state = self._load()
        except WatchError as e:
            # 观察数据损坏不应拖垮日志服务：观察接口降级为 500，
            # 录入/续读等日志功能照常工作（见 tests/test_watch.py W7）。
            self._load_error = str(e)

    def _guard_loaded(self):
        if self._load_error is not None:
            raise WatchError(self._load_error)

    # ---------- 持久化 ----------

    def _load(self):
        """返回 None（无轮次）或 dict。文件损坏直接报错，不静默丢结论。"""
        try:
            with open(self._path, "rb") as f:
                blob = f.read()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise WatchError(f"读取 {WATCH_FILE} 失败：{e}") from e
        if len(blob) < _HEAD.size + _CRC.size:
            raise WatchError(f"{WATCH_FILE} 已损坏：长度不足")
        body, crc_blob = blob[:-_CRC.size], blob[-_CRC.size:]
        if zlib.crc32(body) != _CRC.unpack(crc_blob)[0]:
            raise WatchError(f"{WATCH_FILE} 已损坏：CRC 校验失败")
        try:
            magic, state, start_seq, end_seq, dlen, result_seq, slen = \
                _HEAD.unpack(body[:_HEAD.size])
            if magic != _WATCH_MAGIC or state not in (_STATE_ACTIVE, _STATE_FINISHED):
                raise WatchError(f"{WATCH_FILE} 已损坏：头部非法")
            tail = body[_HEAD.size:]
            if len(tail) != dlen + slen:
                raise WatchError(f"{WATCH_FILE} 已损坏：字段长度不符")
            device = tail[:dlen].decode("utf-8")
            summary = tail[dlen:].decode("utf-8")
        except (struct.error, UnicodeDecodeError, WatchError) as e:
            if isinstance(e, WatchError):
                raise
            raise WatchError(f"{WATCH_FILE} 已损坏：{e}") from e
        rec = {
            "state": state,
            "device": device,
            "start_seq": start_seq,
            "end_seq": end_seq,
            "result_seq": result_seq,
            "result_summary": summary,
        }
        return rec

    def _persist(self, rec):
        """原子落盘；失败抛 WatchError，磁盘上的旧状态保持不变。"""
        dev_b = rec["device"].encode("utf-8")
        sum_b = rec["result_summary"].encode("utf-8")
        body = _HEAD.pack(_WATCH_MAGIC, rec["state"], rec["start_seq"],
                          rec["end_seq"], len(dev_b), rec["result_seq"],
                          len(sum_b)) + dev_b + sum_b
        blob = body + _CRC.pack(zlib.crc32(body))
        try:
            with open(self._tmp, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.replace(self._tmp, self._path)      # 原子提交点
            dirfd = os.open(self.dir, os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError as e:
            try:
                os.unlink(self._tmp)
            except OSError:
                pass
            raise WatchError(f"保存 {WATCH_FILE} 失败：{e}") from e

    # ---------- 轮次操作 ----------

    def start(self, device, last_committed_seq):
        """开启新一轮观察。已在观察中则拒绝；保存失败保留此前状态。"""
        device = (device or "").strip()
        if not device:
            raise WatchError("设备号不能为空")
        if len(device.encode("utf-8")) > _MAX_DEVICE_BYTES:
            raise WatchError(f"设备号超过 {_MAX_DEVICE_BYTES} 字节上限")
        with self._lock:
            if self._load_error is not None:
                # 观察数据已损坏：开启新一轮会整体覆盖坏文件，是网页侧的自愈入口；
                # 坏文件期间结束/复查不可用，GET /watch 持续报错直到覆盖完成。
                pass
            elif self._state is not None and \
                    self._state["state"] == _STATE_ACTIVE:
                raise WatchConflict("已有进行中的观察，请先结束当前一轮")
            rec = {
                "state": _STATE_ACTIVE,
                "device": device,
                "start_seq": last_committed_seq,
                "end_seq": 0,
                "result_seq": 0,
                "result_summary": "",
            }
            self._persist(rec)   # 失败则旧 _state 不动
            self._state = rec
            self._load_error = None
            return dict(rec)

    def end(self, logstore):
        """结束当前轮次：只看截至终点的日志，固定首条故障结论。"""
        with self._lock:
            self._guard_loaded()
            if self._state is None or self._state["state"] != _STATE_ACTIVE:
                raise WatchConflict("当前没有进行中的观察")
            end_seq = logstore.last_committed_seq()
            rec = dict(self._state)
            rec["state"] = _STATE_FINISHED
            rec["end_seq"] = end_seq
            hit = logstore.find_first_fault(
                rec["device"], rec["start_seq"] + 1, end_seq)
            if hit is None:
                rec["result_seq"] = 0
                rec["result_summary"] = ""
            else:
                rec["result_seq"] = hit["seq"]
                rec["result_summary"] = hit["summary"]
            self._persist(rec)   # 失败则轮次仍为进行中，可重试
            self._state = rec
            return dict(rec)

    # ---------- 读取 ----------

    def view(self, logstore=None):
        """对外视图；进行中可带 logstore 实时查起点之后的首条故障。"""
        with self._lock:
            self._guard_loaded()
            if self._state is None:
                return {"state": "idle"}
            rec = dict(self._state)
        if rec["state"] == _STATE_ACTIVE:
            out = {
                "state": "active",
                "device": rec["device"],
                "start_seq": rec["start_seq"],
                "last_seq": logstore.last_committed_seq() if logstore else 0,
                "first_fault": None,
            }
            if logstore is not None:
                hit = logstore.find_first_fault(
                    rec["device"], rec["start_seq"] + 1,
                    logstore.last_committed_seq())
                if hit is not None:
                    out["first_fault"] = {
                        "seq": hit["seq"],
                        "ts": hit["ts"],
                        "summary": hit["summary"],
                    }
            return out
        result = None
        if rec["result_seq"]:
            result = {"seq": rec["result_seq"], "summary": rec["result_summary"]}
        return {
            "state": "finished",
            "device": rec["device"],
            "start_seq": rec["start_seq"],
            "end_seq": rec["end_seq"],
            "result": result,   # None 即「未见故障」
        }

    # ---------- 统计 ----------

    def augment_stats(self, stats):
        """把观察数据文件并入 /stats 的磁盘预算统计。"""
        for name in (WATCH_FILE, WATCH_TMP):
            p = os.path.join(self.dir, name)
            try:
                st = os.stat(p)
            except FileNotFoundError:
                continue
            stats["files"][name] = {
                "bytes": st.st_size,
                "disk_bytes": st.st_blocks * 512,
            }
            stats["total_bytes"] += st.st_size
            stats["total_disk_bytes"] += st.st_blocks * 512
        stats["within_budget"] = stats["total_disk_bytes"] <= stats["disk_budget_bytes"]
        return stats
