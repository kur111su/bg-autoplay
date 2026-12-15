"""macOS 鼠标操作和窗口位置（只用 ctypes 调系统框架，不装第三方包）。

需要权限：运行它的程序（终端）要在「系统设置 → 隐私与安全性 → 辅助功能」里打开，否则点击不生效。
坐标都是屏幕「点」（不是像素），原点在主屏左上角。

安全机制：
- 随时把鼠标甩到屏幕左上角 (x <= 8, y <= 8) 会立刻触发 FailsafeAbort 急停。
"""

import ctypes
import ctypes.util
import math
import random
import subprocess
import time

cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))


class FailsafeAbort(Exception):
    """鼠标移到屏幕左上角触发急停。"""


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


cg.CGEventCreate.restype = ctypes.c_void_p
cg.CGEventCreate.argtypes = [ctypes.c_void_p]
cg.CGEventGetLocation.restype = CGPoint
cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
cf.CFRelease.argtypes = [ctypes.c_void_p]
cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
cg.CGRectMakeWithDictionaryRepresentation.argtypes = [ctypes.c_void_p, ctypes.POINTER(CGRect)]
cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
cg.CGPreflightPostEventAccess.restype = ctypes.c_bool
cg.CGRequestPostEventAccess.restype = ctypes.c_bool
cf.CFArrayGetCount.restype = ctypes.c_long
cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
cf.CFDictionaryGetValue.restype = ctypes.c_void_p
cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
cf.CFStringCreateWithCString.restype = ctypes.c_void_p
cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
cf.CFStringGetCString.restype = ctypes.c_bool
cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

UTF8 = 0x08000100
DOWN, UP, RDOWN, RUP, MOVED, DRAGGED = 1, 2, 3, 4, 5, 6
CLICK_STATE = 1  # kCGMouseEventClickState

# 缓存常用 CFString key，避免高频轮询产生 CoreFoundation 内存泄漏
_K_OWNER = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerName", UTF8)
_K_NUM = cf.CFStringCreateWithCString(None, b"kCGWindowNumber", UTF8)
_K_LAYER = cf.CFStringCreateWithCString(None, b"kCGWindowLayer", UTF8)
_K_BOUNDS = cf.CFStringCreateWithCString(None, b"kCGWindowBounds", UTF8)
_K_ALPHA = cf.CFStringCreateWithCString(None, b"kCGWindowAlpha", UTF8)

FAILSAFE_CORNER = 8.0


def _str(v):
    if not v:
        return ""
    buf = ctypes.create_string_buffer(512)
    return buf.value.decode() if cf.CFStringGetCString(v, buf, 512, UTF8) else ""


def can_post():
    """终端有没有辅助功能权限（没有就弹系统请求）。"""
    if cg.CGPreflightPostEventAccess():
        return True
    cg.CGRequestPostEventAccess()
    return False


def cursor_pos():
    """当前系统鼠标真实位置 (x, y)（屏幕点）。"""
    e = cg.CGEventCreate(None)
    if not e:
        return (0.0, 0.0)
    try:
        pt = cg.CGEventGetLocation(e)
        return (float(pt.x), float(pt.y))
    finally:
        cf.CFRelease(e)


def check_failsafe():
    """如果鼠标被甩到屏幕左上角，立刻抛 FailsafeAbort 急停。"""
    x, y = cursor_pos()
    if x <= FAILSAFE_CORNER and y <= FAILSAFE_CORNER:
        raise FailsafeAbort("检测到鼠标位于屏幕左上角，触发紧急停止")


def frontmost_owner(min_size=200):
    """返回当前最前面有效普通窗口（layer=0、非透明、足够大）所属应用名。"""
    arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
    if not arr:
        return ""
    try:
        for i in range(cf.CFArrayGetCount(arr)):
            d = cf.CFArrayGetValueAtIndex(arr, i)
            layer = ctypes.c_int(0)
            cf.CFNumberGetValue(cf.CFDictionaryGetValue(d, _K_LAYER), 3, ctypes.byref(layer))
            if layer.value != 0:
                continue
            alpha = ctypes.c_double(1.0)
            av = cf.CFDictionaryGetValue(d, _K_ALPHA)
            if av:
                cf.CFNumberGetValue(av, 13, ctypes.byref(alpha))
                if alpha.value <= 0.01:
                    continue
            r = CGRect()
            if not cg.CGRectMakeWithDictionaryRepresentation(cf.CFDictionaryGetValue(d, _K_BOUNDS), ctypes.byref(r)):
                continue
            if r.size.width < min_size or r.size.height < min_size:
                continue
            owner = _str(cf.CFDictionaryGetValue(d, _K_OWNER))
            if owner and owner not in ("BetterDisplay", "Window Server"):
                return owner
    finally:
        cf.CFRelease(arr)
    return ""


def activate_app(owner="Hearthstone", wait=0.50):
    """尽量把炉石拉到前台（用原生 open -a，不触发 AppleScript 权限弹窗）。
    只要炉石窗口存在就放行，避免被悬浮窗/副屏工具误判挡住而跳过所有点击。
    """
    if not window_bounds(owner):
        return False
    if frontmost_owner() == owner:
        return True
    try:
        subprocess.run(
            ["open", "-a", owner],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0,
        )
        t0 = time.time()
        while time.time() - t0 < wait:
            if frontmost_owner() == owner:
                time.sleep(0.08)
                return True
            time.sleep(0.05)
    except Exception:
        pass
    time.sleep(0.08)
    return True


def window_id(owner="Hearthstone"):
    """炉石主窗口的 CGWindowID（screencapture -l 用）。"""
    arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
    if not arr:
        return None
    try:
        for i in range(cf.CFArrayGetCount(arr)):
            d = cf.CFArrayGetValueAtIndex(arr, i)
            if _str(cf.CFDictionaryGetValue(d, _K_OWNER)) != owner:
                continue
            layer, num = ctypes.c_int(0), ctypes.c_int(0)
            cf.CFNumberGetValue(cf.CFDictionaryGetValue(d, _K_LAYER), 3, ctypes.byref(layer))
            if layer.value == 0:
                cf.CFNumberGetValue(cf.CFDictionaryGetValue(d, _K_NUM), 3, ctypes.byref(num))
                return num.value
    finally:
        cf.CFRelease(arr)
    return None


def window_bounds(owner="Hearthstone"):
    """炉石主窗口 (x, y, w, h)，屏幕点；找不到返回 None。标题栏也算在内（全屏 / 无边框时没有）。"""
    arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)  # 屏幕上的窗口，不含桌面元素
    if not arr:
        return None
    best = None
    try:
        for i in range(cf.CFArrayGetCount(arr)):
            d = cf.CFArrayGetValueAtIndex(arr, i)
            if _str(cf.CFDictionaryGetValue(d, _K_OWNER)) != owner:
                continue
            layer = ctypes.c_int(0)
            cf.CFNumberGetValue(cf.CFDictionaryGetValue(d, _K_LAYER), 3, ctypes.byref(layer))
            if layer.value != 0:
                continue
            r = CGRect()
            if cg.CGRectMakeWithDictionaryRepresentation(cf.CFDictionaryGetValue(d, _K_BOUNDS), ctypes.byref(r)):
                b = (r.origin.x, r.origin.y, r.size.width, r.size.height)
                if best is None or b[2] * b[3] > best[2] * best[3]:
                    best = b
    finally:
        cf.CFRelease(arr)
    return best


def _post(kind, x, y, clicks=1, button=0):
    e = cg.CGEventCreateMouseEvent(None, kind, CGPoint(x, y), button)
    if kind in (DOWN, UP, RDOWN, RUP):
        cg.CGEventSetIntegerValueField(e, CLICK_STATE, clicks)
    cg.CGEventPost(0, e)
    cf.CFRelease(e)


def _jitter(v, amp=1.2):
    return v + random.uniform(-amp, amp) if amp > 0 else v


def move(x, y, smooth=True, steps=8, dt=0.011):
    """移动光标：默认从当前位置平滑滑过去，触发 Unity 悬停高亮更稳。"""
    check_failsafe()
    if smooth:
        sx, sy = cursor_pos()
        dist = math.hypot(x - sx, y - sy)
        if dist >= 10.0:
            n = max(4, min(steps, int(dist / 55.0) + 4))
            for k in range(1, n + 1):
                t = k / n
                s = t * t * (3.0 - 2.0 * t)
                _post(MOVED, sx + (x - sx) * s, sy + (y - sy) * s)
                time.sleep(dt)
            return
    _post(MOVED, x, y)


def click(x, y, hold=0.09, jitter=1.2):
    """平滑移过去、悬停到位再按下并停留释放，防止 Unity 按钮漏点击。"""
    tx, ty = _jitter(x, jitter), _jitter(y, jitter)
    move(tx, ty)
    time.sleep(random.uniform(0.08, 0.11))
    check_failsafe()
    _post(DOWN, tx, ty)
    time.sleep(random.uniform(hold * 0.9, hold * 1.15))
    _post(UP, tx, ty)
    time.sleep(0.06)  # 松手后原地停留两帧，防止紧接着 park 移走光标导致 Unity 取消 OnPointerClick


def right_click(x, y, hold=0.06):
    """右键取消（卡住的指向箭头或拿在手里的牌）。"""
    move(x, y, smooth=False)
    time.sleep(0.04)
    _post(RDOWN, x, y, button=1)
    time.sleep(hold)
    _post(RUP, x, y, button=1)
    time.sleep(0.04)


def drag(x0, y0, x1, y1, steps=None, dt=0.013, jitter=1.2, slow=False):
    """平滑贝塞尔弧线拖拽（买、卖、打出、换位、拖到目标都用这个）。

    slow=True 用于重试/关键确认：加长悬停、拿起与落点停顿，提升卡顿/动画期成功率。
    """
    sx, sy = _jitter(x0, jitter), _jitter(y0, jitter)
    ex, ey = _jitter(x1, jitter), _jitter(y1, jitter)
    dist = math.hypot(ex - sx, ey - sy)

    if steps is None:
        steps = max(12, min(22, int(dist / 28.0) + 10))
    if slow:
        steps = max(steps, 20)
        dt = max(dt, 0.016)

    # 生成一个极轻微的法向控制点，让拖拽轨迹略带弧度更像真人手势
    mx, my = (sx + ex) * 0.5, (sy + ey) * 0.5
    if dist > 20.0:
        nx, ny = -(ey - sy) / dist, (ex - sx) / dist
        arc = random.uniform(-1.0, 1.0) * min(14.0, dist * 0.04)
        cx, cy = mx + nx * arc, my + ny * arc
    else:
        cx, cy = mx, my

    move(sx, sy)
    time.sleep(0.13 if slow else 0.085)    # 等卡牌/随从悬停高亮
    check_failsafe()
    _post(DOWN, sx, sy)
    time.sleep(0.15 if slow else 0.11)     # 等 Unity 捕获拿起事件

    for k in range(1, steps + 1):
        t = k / steps
        s = t * t * (3.0 - 2.0 * t)        # smoothstep 缓动
        u = 1.0 - s
        px = u * u * sx + 2.0 * u * s * cx + s * s * ex
        py = u * u * sy + 2.0 * u * s * cy + s * s * ey
        _post(DRAGGED, px, py)
        time.sleep(dt)
        if k % 6 == 0:
            check_failsafe()

    # 落点再发一帧稳定坐标，让炉石场上空位/目标高亮完全就位再松手
    _post(DRAGGED, ex, ey)
    time.sleep(0.15 if slow else 0.11)
    _post(UP, ex, ey)
    time.sleep(0.05)
