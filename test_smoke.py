# -*- coding: utf-8 -*-
"""Smoke-тест main.py с моками: конфиг, координаты, скриншот-флоу, текст."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types

# ---------- моки внешних библиотек (в песочнице Linux их нет/нельзя запускать) ----------
mss_mod = types.ModuleType("mss")
class _FakeShot:
    rgb = b"\x00" * 3
    size = (2, 2)
class _FakeSct:
    monitors = [None, {"left": 0, "top": 0, "width": 2, "height": 2}]
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def grab(self, mon): return _FakeShot()
mss_mod.mss = _FakeSct
mss_tools = types.ModuleType("mss.tools")
def _to_png(rgb, size, output=None):
    with open(output, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
mss_tools.to_png = _to_png
mss_mod.tools = mss_tools
sys.modules["mss"] = mss_mod
sys.modules["mss.tools"] = mss_tools

pystray_mod = types.ModuleType("pystray")
class _Icon:
    def __init__(self, *a, **k):
        self.notices = []
        self.stopped = False
    def notify(self, msg, title=None): self.notices.append((title, msg))
    def stop(self): self.stopped = True
    def run(self): pass
class _MenuItem:
    def __init__(self, *a, **k): pass
class _Menu:
    SEPARATOR = object()  # как в реальном pystray (_base.Menu.SEPARATOR)
    def __init__(self, *a, **k): pass
pystray_mod.Icon = _Icon
pystray_mod.MenuItem = _MenuItem
pystray_mod.Menu = _Menu
sys.modules["pystray"] = pystray_mod

pil_mod = types.ModuleType("PIL")
pil_image = types.ModuleType("PIL.Image")
pil_draw = types.ModuleType("PIL.ImageDraw")
class _Img:
    def __init__(self, *a, **k): pass
class _Draw:
    def __init__(self, *a, **k): pass
    def rounded_rectangle(self, *a, **k): pass
    def ellipse(self, *a, **k): pass
    def rectangle(self, *a, **k): pass
pil_image.new = lambda *a, **k: _Img()
pil_draw.Draw = lambda *a, **k: _Draw()
pil_mod.Image = pil_image
pil_mod.ImageDraw = pil_draw
sys.modules["PIL"] = pil_mod
sys.modules["PIL.Image"] = pil_image
sys.modules["PIL.ImageDraw"] = pil_draw

# tkinter тоже мокаем (нет дисплея)
tk_mod = types.ModuleType("tkinter")
class _TkStub:
    def __init__(self): raise RuntimeError("no display in sandbox")
tk_mod.Tk = _TkStub
sys.modules["tkinter"] = tk_mod

# ---------- импорт main ----------
import main

# работаем во временной папке, чтобы не засорять репозиторий
tmp = tempfile.mkdtemp(prefix="aidota_test_")
main.CONFIG_PATH = os.path.join(tmp, "config.json")
main.LOG_PATH = os.path.join(tmp, "ai_dota.log")

failures = []
def check(name, cond, extra=""):
    if cond:
        print("OK   %s" % name)
    else:
        failures.append(name)
        print("FAIL %s %s" % (name, extra))

# 1. Первый запуск создаёт config.json с дефолтами
cfg = main.load_config()
check("config создан", os.path.exists(main.CONFIG_PATH))
data = json.load(open(main.CONFIG_PATH, encoding="utf-8"))
check("config == дефолтам", data == main.DEFAULT_CONFIG, str(data))

# 2. Валидация координат: дефолты проходят
try:
    main.check_coords(cfg)
    check("координаты ок", True)
except Exception as e:
    check("координаты ок", False, str(e))

# 3. Плохие координаты -> ConfigError
bad = dict(cfg); bad["coords_send_button"] = [0, 0]
try:
    main.check_coords(bad)
    check("bad coords -> ConfigError", False, "не выброшено")
except main.ConfigError:
    check("bad coords -> ConfigError", True)
bad2 = dict(cfg); bad2["coords_first_image"] = "200,1400"
try:
    main.check_coords(bad2)
    check("string coords -> ConfigError", False, "не выброшено")
except main.ConfigError:
    check("string coords -> ConfigError", True)

# 4. Повреждённый JSON -> ConfigError
with open(main.CONFIG_PATH, "w") as f:
    f.write("{broken")
try:
    main.load_config()
    check("битый json -> ConfigError", False, "не выброшено")
except main.ConfigError:
    check("битый json -> ConfigError", True)
os.remove(main.CONFIG_PATH)
main.save_config(cfg)  # восстановить

# 5. Экранирование текста
q = main._quote_for_shell('привет "мир" $x `y` \\ конец\nперенос')
check("экранирование", q == '"привет \\"мир\\" \\$x \\`y\\` \\\\ конец перенос"', q)

# 6. ensure_device: adb devices пуст -> AdbError
calls = []
def fake_run(args, timeout=20):
    calls.append(list(args))
    class R: stdout = "List of devices attached\n\n"
    if args[:2] == ["adb", "devices"]:
        return R()
    return R()
real_run = main._run
main._run = fake_run
try:
    main.ensure_device(cfg)
    check("пустые devices -> AdbError", False, "не выброшено")
except main.AdbError as e:
    check("пустые devices -> AdbError", "пуст" in str(e), str(e))
check("adb connect вызван", any(c[:2] == ["adb", "connect"] for c in calls), str(calls))

# 6b. adb нашёл устройство -> ок
def fake_run2(args, timeout=20):
    class R: pass
    r = R()
    r.stdout = ("List of devices attached\n"
                "192.168.1.1.100:5555\tdevice\n" if False else
                "List of devices attached\n192.168.1.100:40859\tdevice\n")
    return r
main._run = fake_run2
try:
    main.ensure_device(cfg)
    check("устройство найдено", True)
except Exception as e:
    check("устройство найдено", False, str(e))

# 6c. FileNotFoundError -> AdbError про PATH
def fake_run3(args, timeout=20):
    raise FileNotFoundError("adb")
main._run = fake_run3
try:
    main.ensure_device(cfg)
    check("нет adb -> AdbError", False, "не выброшено")
except main.AdbError as e:
    check("нет adb -> AdbError", "PATH" in str(e), str(e))
main._run = real_run

# 7. Полный флоу скриншота с мокнутым _run (проверка последовательности команд)
seq = []
def fake_run_seq(args, timeout=20):
    seq.append([str(a) for a in args])
    class R: stdout = "List of devices attached\ndev\tdevice\n"
    return R()
main._run = fake_run_seq
sleeps = []
real_sleep = main.time.sleep
main.time.sleep = lambda s: sleeps.append(s)
main.notify = lambda t, m: notices.append((t, m))
notices = []

main.do_screenshot()

push = [c for c in seq if c[:2] == ["adb", "push"]]
check("push выполнен", len(push) == 1 and push[0][2].endswith("ai_dota_shot.png")
      and push[0][3] == "/sdcard/Pictures/PC_Screenshots/latest.png", str(push))
scan = [c for c in seq if "android.intent.action.MEDIA_SCANNER_SCAN_FILE" in c]
check("media scan broadcast", len(scan) == 1 and
      "file:///sdcard/Pictures/PC_Screenshots/latest.png" in scan[0], str(scan))
taps = [c for c in seq if c[:3] == ["adb", "shell", "input"]]
check("3 тапа: плюс, фото, поле ввода", len(taps) == 3, str(taps))
check("3-й тап — поле ввода после фото",
      len(taps) == 3 and taps[2][4:] == ["450", "1600"], str(taps))
check("паузы 2.5 / 1.0 / 1.5 / 0.5", sleeps == [2.5, 1.0, 1.5, 0.5], str(sleeps))
check("локальный скриншот удалён",
      not os.path.exists(os.path.join(tempfile.gettempdir(), "ai_dota_shot.png")))
check("уведомление «Готово»", any(n[1].startswith("Скриншот") for n in notices), str(notices))
check("флоу отработал без ошибок", all("Ошибка" not in n[0] for n in notices), str(notices))

# 8. Скриншот при пустых устройствах -> уведомление-ошибка, файл удалён
seq.clear(); notices.clear(); sleeps.clear()
def fake_run_err(args, timeout=20):
    seq.append([str(a) for a in args])
    class R: stdout = "List of devices attached\n\n"
    return R()
main._run = fake_run_err
main.do_screenshot()
check("ошибка -> уведомление", any("Ошибка" in n[0] for n in notices), str(notices))
check("локальный файл удалён после ошибки",
      not os.path.exists(os.path.join(tempfile.gettempdir(), "ai_dota_shot.png")))

# 9. send_text: тап поля ввода -> broadcast -> пауза 0.5 -> tap кнопки отправки
seq.clear(); sleeps.clear(); notices.clear()
def fake_run_ok(args, timeout=20):
    seq.append([str(a) for a in args])
    class R: stdout = "List of devices attached\ndev\tdevice\n"
    return R()
main._run = fake_run_ok
main.send_text(cfg, 'тест "кавычки" $x')
taps = [c for c in seq if c[:3] == ["adb", "shell", "input"]]
bcast = [c for c in seq if len(c) == 3 and c[1] == "shell" and c[2].startswith("am broadcast")]
check("ADB_INPUT_TEXT broadcast", len(bcast) == 1 and
      'ADB_INPUT_TEXT --es msg "тест \\"кавычки\\" \\$x"' in bcast[0][2], str(bcast))
check("сначала тап поля ввода (текст), потом broadcast, потом send",
      len(taps) == 2
      and taps[0][4:] == ["450", "1700"]
      and seq.index(taps[0]) < seq.index(bcast[0]) < seq.index(taps[1])
      and taps[1][4:] == ["1000", "1500"],
      "taps=%s bcast=%s seq=%s" % (taps, bcast, seq))
check("паузы 0.5 (поле) и 0.5 (перед отправкой)", sleeps == [0.5, 0.5], str(sleeps))

# 9b. just_send (Ctrl+Shift+F): тап поля -> пауза 0.5 -> тап «Отправить», без broadcast
seq.clear(); sleeps.clear(); notices.clear()
main.just_send()
taps = [c for c in seq if c[:3] == ["adb", "shell", "input"]]
check("just_send: ровно 2 тапа (поле + отправка)",
      len(taps) == 2
      and taps[0][4:] == ["450", "1700"]
      and taps[1][4:] == ["1000", "1500"], str(taps))
check("just_send: без ADB_INPUT_TEXT",
      not any("ADB_INPUT_TEXT" in " ".join(c) for c in seq), str(seq))
check("just_send: пауза 0.5", sleeps == [0.5], str(sleeps))
check("just_send: уведомление Готово",
      any(n[0] == "Готово" for n in notices), str(notices))
check("hotkey_quick_send в дефолтах",
      main.DEFAULT_CONFIG.get("hotkey_quick_send") == "ctrl+shift+f")

main.time.sleep = real_sleep  # возвращаем настоящий sleep до асинхронных тестов

# 10. Иконка и меню строятся
img = main.make_icon_image()
check("иконка создаётся", img is not None)
menu = main.build_menu()
check("меню строится", menu is not None)

# 11. Хоткеи: парсер комбо + диспетчеризация + отказоустойчивость на Linux
mods, vk = main._parse_hotkey("ctrl+shift+a")
check("парсер ctrl+shift+a", mods == 0x0002 | 0x0004 and vk == 0x41, str((mods, vk)))
mods2, vk2 = main._parse_hotkey("CTRL+shift+f5")
check("парсер CTRL+shift+f5", mods2 == 6 and vk2 == 0x74, str((mods2, vk2)))
for bad in ("ctrl+shit", "ctrl+shift", "f25"):
    try:
        main._parse_hotkey(bad)
        check("плохой хоткей %r -> ValueError" % bad, False, "не выброшено")
    except ValueError:
        check("плохой хоткей %r -> ValueError" % bad, True)
main.register_hotkeys(cfg)   # в Linux — только лог и выход, без падения
check("register_hotkeys не падает не на Windows", True)
fired = []
main._dispatch_hotkey("тест", lambda: fired.append(1))
deadline = time.time() + 2
while not fired and time.time() < deadline:
    time.sleep(0.01)
check("диспетчер запускает задачу", fired == [1], str(fired))

# 12. notify не падает без ICON
main.ICON = None
main.notify("x", "y")
check("notify без ICON не падает", True)

# 13. Лог пишется
main.log("test-line")
check("лог пишется",
      os.path.exists(main.LOG_PATH)
      and "test-line" in open(main.LOG_PATH, encoding="utf-8").read())

# 14. UI-поток: pending ставится, Tk падает без дисплея, pending снимается,
#     поток переиспользуется (не создаётся заново на каждый вызов)
check("до вызова pending=False", main._ui_pending is False)
main.open_text_window()
check("pending=True сразу после вызова", main._ui_pending is True)
deadline = time.time() + 3
while main._ui_pending and time.time() < deadline:
    time.sleep(0.05)
check("pending снят после отказа Tk", main._ui_pending is False)
check("UI-поток жив", main._ui_thread is not None and main._ui_thread.is_alive())
ui_thread_first = main._ui_thread
main.open_text_window()
check("повторный вызов переиспользует тот же поток", main._ui_thread is ui_thread_first)
deadline = time.time() + 3
while main._ui_pending and time.time() < deadline:
    time.sleep(0.05)
check("pending снят во второй раз", main._ui_pending is False)

# 15. Фокус окна: базовый путь (tk) вызывается, win32-часть на Linux пропускается
class _RootStub:
    def __init__(self): self.calls = []
    def update(self): self.calls.append("update")
    def lift(self): self.calls.append("lift")
    def attributes(self, *a): self.calls.append("attributes")
    def focus_force(self): self.calls.append("focus_force")
    def after(self, *a): self.calls.append("after")
    def winfo_id(self): return 1

class _EntryStub:
    def __init__(self): self.calls = []
    def focus_set(self): self.calls.append("focus_set")

_rs, _es = _RootStub(), _EntryStub()
main._focus_text_window(_rs, _es)
check("фокус: update/lift/attributes/focus_force/focus_set",
      _rs.calls == ["update", "lift", "attributes", "focus_force"]
      and _es.calls == ["focus_set"],
      "root=%s entry=%s" % (_rs.calls, _es.calls))

# cleanup
main._run = real_run
main.time.sleep = real_sleep
shutil.rmtree(tmp, ignore_errors=True)

print()
if failures:
    print("FAILED: %s" % failures)
    sys.exit(1)
print("ALL TESTS PASSED")
