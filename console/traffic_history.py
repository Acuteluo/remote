"""单个后台采样器读 ECS，浏览器只查本地分钟统计。时间按控制台所在时区。"""
from contextlib import closing
from datetime import date, datetime, timedelta
import fcntl
import sqlite3
import threading
import time

import meow_relay as relay

# 后台采样间隔(秒): 设为 1 分钟(60s), 把每小时 SSH 采样从 720 次降到 60 次(降 12 倍),
# 本机采样本身仅约 ~0.02 MB/小时, 同时首页“近一小时”分钟图仍保持逐分钟实时更新;
# record() 会按秒把跨分钟增量精确拆分到对应分钟桶, 保证字节 100% 守恒。
INTERVAL = 60
_latest = (None, None)
_history_error = False


def record(db, start, end, tx, rx):
    """只分摊相邻读数；跨分钟按秒拆分，余数给后段，保证字节守恒。"""
    if not 0 < end - start <= 3 * INTERVAL or min(tx, rx) < 0:
        return
    with db:
        while start < end:
            minute = int(start // 60) * 60
            stop = min(end, minute + 60)
            fraction = (stop - start) / (end - start)
            sent, received = round(tx * fraction), round(rx * fraction)
            local = datetime.fromtimestamp(minute)
            db.execute("""INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?)
                          ON CONFLICT(minute) DO UPDATE SET
                          tx=tx+excluded.tx, rx=rx+excluded.rx, seconds=seconds+excluded.seconds""",
                       (minute, local.date().isoformat(), local.hour, sent, received, stop - start))
            tx, rx, start = tx - sent, rx - received, stop


def history_path(cfg):
    return relay.DATA / ("usage-" + relay.identity(cfg) + ".sqlite3")


def open_history(cfg):
    db = sqlite3.connect(history_path(cfg), timeout=2)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("""CREATE TABLE IF NOT EXISTS usage (
        minute INTEGER PRIMARY KEY, day TEXT, hour INTEGER, tx INTEGER, rx INTEGER, seconds REAL)""")
    db.execute("CREATE INDEX IF NOT EXISTS by_day ON usage(day,hour)")
    return db


def sample_loop(audit):
    global _latest, _history_error
    db = previous = source = last_day = None
    delay = INTERVAL
    while True:
        began = time.monotonic()
        try:
            cfg, snapshot, counts = relay.sample_traffic()
            if cfg != source:
                if db is not None:
                    db.close()
                db = previous = last_day = None
                source = cfg
            _latest = (cfg, snapshot)
            if cfg:
                now = time.time()
                today = date.today()
                if db is None:
                    db = open_history(cfg)
                if last_day != today:
                    with db:
                        db.execute("DELETE FROM usage WHERE day < ?", ((today - timedelta(days=6)).isoformat(),))
                    last_day = today
                rx, tx = counts
                if previous:
                    at, old_rx, old_tx = previous
                    record(db, at, now, tx - old_tx, rx - old_rx)
                previous = now, rx, tx
                _history_error = False
            # 离线时逐步退避(上限 15 分钟), 配置禁用时只检查本地配置(30 秒一次, 不走网络)。
            if cfg:
                delay = INTERVAL
            elif snapshot.get("disabled"):
                delay = 30
            else:
                delay = min(900, max(60, delay * 2))
        except Exception as exc:
            previous = None
            if db is not None:
                db.close()
                db = None
            if not _history_error:
                audit("traffic", "采样失败 " + type(exc).__name__)
            _history_error = True
            delay = min(900, max(60, delay * 2))
        time.sleep(max(1, delay - (time.monotonic() - began)))


def start(audit):
    # 同一工作树的临时测试实例不能再采一份并重复累计。
    def run():
        with open(relay.DATA / "traffic.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            sample_loop(audit)
    threading.Thread(target=run, name="traffic", daemon=True).start()


def query(db, params, now):
    today = datetime.fromtimestamp(now).date()
    days = [(today - timedelta(days=i)).isoformat() for i in reversed(range(7))]
    day = params.get("day", [None])[0]
    if day not in days:
        day = days[-1]
    hour = params.get("hour", [""])[0]
    hour = int(hour) if hour in {str(i) for i in range(24)} else None
    daily = {d: [0, 0, 0] for d in days}
    hours = [[0, 0, 0] for _ in range(24)]
    for d, h, tx, rx, sec in db.execute("""SELECT day,hour,sum(tx),sum(rx),sum(seconds)
            FROM usage WHERE day BETWEEN ? AND ? GROUP BY day,hour""", (days[0], days[-1])):
        for i, value in enumerate((tx, rx, sec)):
            daily[d][i] += value
        if d == day:
            hours[h] = [tx, rx, sec]
    if hour is None:
        start = int(now // 60 - 59) * 60
    else:
        start = int(datetime.fromisoformat(day).replace(hour=hour).timestamp())
    minutes = {m: [tx, rx, sec] for m, tx, rx, sec in db.execute(
        "SELECT minute,tx,rx,seconds FROM usage WHERE minute>=? AND minute<?", (start, start+3600))}

    def bucket(label, values):
        tx, rx, seconds = values
        return [label, tx, rx, round(seconds, 2)]

    return dict(day=day, hour=hour, now=time.strftime("%H:%M:%S", time.localtime(now)),
                days=[bucket(d, daily[d]) for d in days],
                hours=[bucket(f"{i:02}:00", v) for i, v in enumerate(hours)],
                minutes=[bucket(time.strftime("%H:%M", time.localtime(m)), minutes.get(m, (0, 0, 0)))
                         for m in range(start, start+3600, 60)])


def response(params=None):
    try:
        cfg = relay.load()
        if not cfg or not cfg["enabled"]:
            return {"ok": False, "disabled": True}
        source, snapshot = _latest
        if source != cfg and (source is not None or not snapshot or snapshot.get("disabled")):
            snapshot = {"ok": False, "err": "等待服务器采样"}
        if params is None:
            return snapshot
        path = history_path(cfg)
        if not path.exists():
            return {"ok": False, "err": snapshot.get("err", "等待首次采样")}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            data = query(db, params, time.time())
        return dict(data, ok=True, live=snapshot, price=cfg["price"], error=_history_error)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {"ok": False, "err": "请检查本机流量配置和存储"}
