"""FlowStudio: desktop app.  Run: python app.py   (or the FlowStudio.exe built by build_exe.bat)

You enter the video length and (optionally) a prompt. The program asks Gemini to write one connected story split
into 8-second shots, generates every shot in Google Flow using your accounts one after another, and stitches
the clips into one video. You get the separate 8-second clips and the finished video.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from flowstudio.accounts import BudgetStore, make_accounts
from flowstudio.config import Settings, default_output_root
from flowstudio.flow_client import login_profile
from flowstudio.llm import is_billing_problem, is_transient
from flowstudio.pipeline import estimate, import_clips, resume_run, run_new, stitch_folder
from flowstudio.planner import MAX_SEGMENTS, SEGMENT_SECONDS, STYLES, Plan
from flowstudio.selectors import load_selectors, selectors_path

STYLE_LABELS = {key: preset["label"] for key, preset in STYLES.items()}
STYLE_KEYS = {label: key for key, label in STYLE_LABELS.items()}
VOICE_LABELS = {"none": "Без озвучки", "gtts": "gTTS (безкоштовно)", "elevenlabs": "ElevenLabs (потрібен ключ)"}
VOICE_KEYS = {label: key for key, label in VOICE_LABELS.items()}

EXPECTED_ERRORS = ("LLMError", "PlanParseError", "ValueError", "PipelineError", "FlowError")


QUOTA_HELP = (
    "Ліміт Gemini вичерпано (його рахують на проєкт Google і на модель).\n\nЩо можна зробити:\n"
    "1. Зачекати хвилину (ліміт на хвилину) або до ≈10:00 за Києвом узимку (денний ліміт).\n"
    "2. У «Налаштування» вказати іншу модель, наприклад Flash-Lite, або додати її в запасні.\n"
    "3. Взяти ключ із ІНШОГО проєкту Google (другий ключ у тому ж проєкті ліміт не збільшує).\n"
    "4. Увімкнути оплату в AI Studio: для одного сценарію це копійки.\n\n"
    "Повне повідомлення Google збережено в журналі нижче."
)
BUSY_HELP = "Сервіс Gemini тимчасово перевантажений. Програма вже пробувала кілька разів: спробуйте за хвилину-дві."


def friendly_error(exc: BaseException) -> str:
    """The text for the error window (the full original message goes to the log, the window may cut it off)."""
    text = str(exc)
    if "Gemini" in text and is_billing_problem(exc):
        return QUOTA_HELP
    if "Gemini" in text and is_transient(exc):
        return BUSY_HELP
    return text if len(text) <= 600 else text[:600] + "…"


def open_path(path: Path) -> None:
    path = Path(path)
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # noqa: S606 (opens the folder in Explorer)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


class App:
    def __init__(self, root=None):
        self.root = root or tk.Tk()
        self.root.title("FlowStudio")
        self.root.geometry("880x820")
        self.root.minsize(780, 700)
        self.settings = Settings.load()
        self.events: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.last_dir: Path | None = None
        self.buttons: list = []
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.drain)

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        style = ttk.Style()
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
        except Exception:
            pass
        pad = {"padx": 10, "pady": 5}
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="FlowStudio", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(outer, text="Одна історія → відрізки по 8 секунд у Google Flow → одне змонтоване відео").pack(anchor="w")

        # 1. video
        box = ttk.LabelFrame(outer, text="1. Відео")
        box.pack(fill="x", pady=(10, 4))
        row = ttk.Frame(box)
        row.pack(fill="x", **pad)
        ttk.Label(row, text="Тривалість, секунд:").pack(side="left")
        self.duration = tk.StringVar(value=str(self.settings.last_duration))
        ttk.Spinbox(row, from_=SEGMENT_SECONDS, to=MAX_SEGMENTS * SEGMENT_SECONDS, increment=SEGMENT_SECONDS,
                    textvariable=self.duration, width=7).pack(side="left", padx=8)
        self.info = tk.StringVar()
        ttk.Label(row, textvariable=self.info, wraplength=560, justify="left").pack(side="left", padx=8)
        self.duration.trace_add("write", lambda *_: self.update_info())
        look = ttk.Frame(box)
        look.pack(fill="x", **pad)
        ttk.Label(look, text="Стиль:").pack(side="left")
        self.style_var = tk.StringVar(value=STYLE_LABELS.get(self.settings.style, STYLE_LABELS["roblox"]))
        ttk.Combobox(look, textvariable=self.style_var, values=list(STYLE_LABELS.values()), state="readonly",
                     width=40).pack(side="left", padx=6)
        ttk.Label(look, text="Озвучка:").pack(side="left", padx=(12, 0))
        self.voice_var = tk.StringVar(value=VOICE_LABELS.get(self.settings.voiceover, VOICE_LABELS["gtts"]))
        ttk.Combobox(look, textvariable=self.voice_var, values=list(VOICE_LABELS.values()), state="readonly",
                     width=26).pack(side="left", padx=6)
        look2 = ttk.Frame(box)
        look2.pack(fill="x", **pad)
        self.vertical_var = tk.BooleanVar(value=self.settings.vertical)
        self.subs_var = tk.BooleanVar(value=self.settings.subtitles)
        ttk.Checkbutton(look2, text="Вертикальне 9:16 (TikTok, Shorts)", variable=self.vertical_var).pack(side="left")
        ttk.Checkbutton(look2, text="Живі субтитри", variable=self.subs_var).pack(side="left", padx=16)
        ttk.Label(box, text="Промпт / ідея (залиште порожнім: ШІ вигадає сценарій сам):").pack(anchor="w", padx=10)
        self.idea = tk.Text(box, height=5, wrap="word", font=("Segoe UI", 10))
        self.idea.pack(fill="x", padx=10, pady=(2, 8))
        self.idea.insert("1.0", self.settings.last_idea)

        # 2. accounts
        box = ttk.LabelFrame(outer, text="2. Акаунти Google (профілі Chrome)")
        box.pack(fill="x", pady=4)
        ttk.Label(box, wraplength=800, justify="left", text=(
            "Впишіть будь-яку назву профілю (наприклад, пошту) і натисніть «Увійти»: відкриється звичайний Chrome, "
            "увійдіть у Google і ПОВНІСТЮ закрийте вікно (перед Стартом усі вікна цього профілю мають бути закриті). "
            "Паролі програма не бачить і не зберігає: вхід живе в профілі Chrome.")).pack(
            anchor="w", padx=10, pady=(4, 2))
        self.account_vars, self.status_vars = [], []
        for i, name in enumerate(self.settings.accounts):
            line = ttk.Frame(box)
            line.pack(fill="x", padx=10, pady=2)
            var, status = tk.StringVar(value=name), tk.StringVar()
            var.trace_add("write", lambda *_: self.update_info())
            ttk.Label(line, text=f"Акаунт {i + 1}:", width=10).pack(side="left")
            ttk.Entry(line, textvariable=var, width=38).pack(side="left", padx=6)
            btn = ttk.Button(line, text="Увійти", command=lambda i=i: self.login(i))
            btn.pack(side="left", padx=6)
            ttk.Label(line, textvariable=status).pack(side="left", padx=6)
            self.account_vars.append(var)
            self.status_vars.append(status)

        # 3. run
        box = ttk.LabelFrame(outer, text="3. Запуск")
        box.pack(fill="x", pady=4)
        opts = ttk.Frame(box)
        opts.pack(fill="x", **pad)
        self.demo = tk.BooleanVar(value=False)
        self.prompts_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Демо-режим (без Gemini і Flow, кольорові відрізки)", variable=self.demo).pack(
            side="left")
        ttk.Checkbutton(opts, text="Лише промпти (без генерації відео)", variable=self.prompts_only).pack(
            side="left", padx=16)
        bar = ttk.Frame(box)
        bar.pack(fill="x", **pad)
        self.start_btn = ttk.Button(bar, text="Старт", command=self.start)
        self.start_btn.pack(side="left")
        ttk.Button(bar, text="Стоп", command=self.stop).pack(side="left", padx=6)
        self.continue_btn = ttk.Button(bar, text="Продовжити…", command=self.resume)
        self.continue_btn.pack(side="left", padx=6)
        self.stitch_btn = ttk.Button(bar, text="Змонтувати з папки…", command=self.stitch_dir)
        self.stitch_btn.pack(side="left", padx=6)
        ttk.Button(bar, text="Відкрити результат", command=self.open_result).pack(side="left", padx=6)
        ttk.Button(bar, text="Налаштування", command=self.settings_dialog).pack(side="right")
        bar2 = ttk.Frame(box)
        bar2.pack(fill="x", **pad)
        ttk.Button(bar2, text="Промпти для Flow…", command=self.show_prompts).pack(side="left")
        self.import_btn = ttk.Button(bar2, text="Додати відрізки з Flow…", command=self.add_clips)
        self.import_btn.pack(side="left", padx=6)
        ttk.Label(bar2, text="Ручний режим: Flow ви керуєте самі у звичайному Chrome, програма робить решту.").pack(
            side="left", padx=8)
        self.buttons = [self.start_btn, self.continue_btn, self.stitch_btn, self.import_btn]

        self.progress_value = tk.DoubleVar(value=0.0)
        ttk.Progressbar(outer, variable=self.progress_value, maximum=100).pack(fill="x", pady=(8, 2))
        self.status = tk.StringVar(value="Готово до роботи")
        ttk.Label(outer, textvariable=self.status).pack(anchor="w")

        self.log_widget = tk.Text(outer, height=12, wrap="word", state="disabled", font=("Consolas", 9))
        self.log_widget.pack(fill="both", expand=True, pady=(6, 0))

        self.update_info()
        self.refresh_account_status()

    # ------------------------------------------------------------------ small helpers
    def collect_settings(self) -> Settings:
        s = self.settings
        s.accounts = [v.get().strip() for v in self.account_vars]
        try:
            s.last_duration = int(self.duration.get())
        except ValueError:
            pass
        s.last_idea = self.idea.get("1.0", "end").strip()
        s.style = STYLE_KEYS.get(self.style_var.get(), s.style)
        s.voiceover = VOICE_KEYS.get(self.voice_var.get(), s.voiceover)
        s.vertical = bool(self.vertical_var.get())
        s.subtitles = bool(self.subs_var.get())
        return s

    def update_info(self) -> None:
        try:
            seconds = int(self.duration.get())
            if seconds < 1:
                raise ValueError
        except (ValueError, tk.TclError):
            self.info.set("Введіть тривалість у секундах (число).")
            return
        s = self.collect_settings()
        e = estimate(s, seconds, len(s.active_accounts()))
        text = f"→ {e['segments']} відрізків × {SEGMENT_SECONDS} с ≈ {e['credits']} кредитів Flow."
        if e["capacity_today"]:
            text += f" Ваших акаунтів вистачає на ≈{e['capacity_today']} відрізків за день"
            text += "." if e["days"] == 1 else f", тож це займе ≈{e['days']} дн."
        else:
            text += f" Один акаунт дає ≈{e['per_account_day']} відрізків на день: потрібно акаунтів на день: {e['accounts_needed']}."
        self.info.set(text)

    def refresh_account_status(self) -> None:
        budget = BudgetStore()
        for var, status in zip(self.account_vars, self.status_vars):
            name = var.get().strip()
            if not name:
                status.set("")
            elif budget.is_blocked(name):
                status.set("Flow заблокував автоматизацію сьогодні")
            elif budget.is_exhausted(name):
                status.set(f"сьогодні: {budget.used(name)} кліп., ліміт вичерпано")
            else:
                status.set(f"сьогодні: {budget.used(name)} кліп.")

    def log(self, message: str) -> None:
        self.events.put(("log", message))

    def report_progress(self, fraction: float, message: str) -> None:
        self.events.put(("progress", (fraction, message)))

    def _append_log(self, message: str) -> None:
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", message + "\n")
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        for b in self.buttons:
            b.configure(state="disabled" if busy else "normal")

    def drain(self) -> None:
        """Runs in the UI thread: shows what the worker thread queued (tkinter must only be touched from here)."""
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "progress":
                    self.progress_value.set(round(payload[0] * 100, 1))
                    self.status.set(payload[1])
                elif kind == "done":
                    self._finish(payload)
        except queue.Empty:
            pass
        self.root.after(100, self.drain)

    def _finish(self, outcome) -> None:
        self._set_busy(False)
        self.refresh_account_status()
        if isinstance(outcome, BaseException):
            self.status.set("Помилка")
            self._append_log(f"Помилка: {outcome}")
            messagebox.showerror("FlowStudio", friendly_error(outcome))
            return
        self.last_dir = getattr(outcome, "out_dir", None) or getattr(outcome, "parent", None)
        final = getattr(outcome, "final", outcome if isinstance(outcome, Path) else None)
        if final:
            self.status.set(f"Готово: {final}")
        elif getattr(getattr(outcome, "report", None), "blocked", None):
            self.status.set("Flow заблокував автоматичну генерацію. Ручний режим: «Промпти для Flow…», потім "
                            "«Додати відрізки з Flow…»")
        elif getattr(outcome, "report", None) is not None:
            self.status.set("Не всі відрізки готові, див. лог. Готові збережено, їх можна дозавершити кнопкою «Продовжити…»")
        else:
            self.status.set("Готово (промпти збережено)")

    def _start_worker(self, fn, *args) -> None:
        if self.worker and self.worker.is_alive():
            return
        self.stop_event.clear()
        self._set_busy(True)
        self.progress_value.set(0.0)

        def run() -> None:
            try:
                self.events.put(("done", fn(*args)))
            except Exception as exc:  # shown to the user; unexpected ones also get a traceback in the log
                if type(exc).__name__ not in EXPECTED_ERRORS:
                    self.log(traceback.format_exc())
                self.events.put(("done", exc))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    # ------------------------------------------------------------------ actions
    def start(self) -> None:
        try:
            seconds = int(self.duration.get())
        except (ValueError, tk.TclError):
            messagebox.showerror("FlowStudio", "Тривалість має бути числом секунд.")
            return
        if not SEGMENT_SECONDS <= seconds <= MAX_SEGMENTS * SEGMENT_SECONDS:
            messagebox.showerror("FlowStudio", f"Тривалість: від {SEGMENT_SECONDS} до {MAX_SEGMENTS * SEGMENT_SECONDS} секунд.")
            return
        s = self.collect_settings()
        demo, prompts_only = self.demo.get(), self.prompts_only.get()
        if not demo and not s.gemini_api_key:
            messagebox.showerror("FlowStudio", "Вкажіть ключ Gemini в «Налаштування» або увімкніть демо-режим.")
            return
        if not demo and not prompts_only and not s.active_accounts():
            messagebox.showerror("FlowStudio", "Додайте хоча б один акаунт Google (назву профілю) і натисніть «Увійти».")
            return
        if not demo and not prompts_only and s.voiceover == "elevenlabs" and not s.elevenlabs_api_key:
            messagebox.showerror("FlowStudio", "Для озвучки ElevenLabs вкажіть її ключ у «Налаштування» або оберіть gTTS.")
            return
        s.save()
        self.log("— новий запуск —")
        self._start_worker(
            lambda: run_new(s, s.last_idea, seconds, demo=demo, prompts_only=prompts_only, log=self.log,
                            progress=self.report_progress, stop=self.stop_event))

    def stop(self) -> None:
        self.stop_event.set()
        self.log("Зупиняю після поточного відрізка…")

    def resume(self) -> None:
        folder = filedialog.askdirectory(title="Папка запуску FlowStudio (де лежить plan.json)",
                                         initialdir=str(default_output_root()))
        if not folder:
            return
        s = self.collect_settings()
        s.save()
        demo = self.demo.get()
        self.log(f"— продовження: {folder} —")
        self._start_worker(lambda: resume_run(s, Path(folder), demo=demo, log=self.log,
                                              progress=self.report_progress, stop=self.stop_event))

    def stitch_dir(self) -> None:
        folder = filedialog.askdirectory(title="Папка з відео-відрізками (.mp4)", initialdir=str(default_output_root()))
        if not folder:
            return
        self.log(f"— монтаж папки: {folder} —")
        self._start_worker(lambda: stitch_folder(Path(folder), None, self.log))

    def login(self, index: int) -> None:
        name = self.account_vars[index].get().strip()
        if not name:
            messagebox.showerror("FlowStudio", "Спершу впишіть назву профілю для цього акаунта.")
            return
        account = make_accounts([name])[0]

        def run() -> None:
            ok = login_profile(account, load_selectors(), log=self.log)
            self.log(f"[{name}] вхід завершено." if ok else f"[{name}] не вдалося відкрити браузер.")

        threading.Thread(target=run, daemon=True).start()

    # ------------------------------------------------------------------ manual mode (Flow driven by you, no automation)
    def _run_folder(self) -> Path | None:
        if self.last_dir and (Path(self.last_dir) / "plan.json").exists():
            return Path(self.last_dir)
        folder = filedialog.askdirectory(title="Папка запуску FlowStudio (де лежить plan.json)",
                                         initialdir=str(default_output_root()))
        return Path(folder) if folder else None

    @staticmethod
    def load_plan(folder: Path) -> Plan:
        return Plan.from_dict(json.loads((Path(folder) / "plan.json").read_text(encoding="utf-8")))

    def copy_to_clipboard(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def show_prompts(self) -> None:
        """A small window with the prompt of every shot and a Copy button: paste them into Flow yourself."""
        folder = self._run_folder()
        if folder is None:
            return
        try:
            plan = self.load_plan(folder)
        except (OSError, ValueError, KeyError) as exc:
            messagebox.showerror("FlowStudio", f"Не вдалося прочитати plan.json: {exc}")
            return
        self.last_dir = folder
        win = tk.Toplevel(self.root)
        win.title("Промпти для Flow")
        hint = ("У Flow: режим «Відео», 8 с, x1" + (", вертикальний формат 9:16" if plan.vertical else "")
                + ". Вставте промпт, дочекайтесь відео й завантажте його. Коли всі відрізки готові, "
                  "натисніть «Додати відрізки з Flow…» у головному вікні.")
        ttk.Label(win, text=hint, wraplength=640, justify="left").pack(anchor="w", padx=10, pady=8)
        row = ttk.Frame(win)
        row.pack(fill="x", padx=10)
        ttk.Label(row, text="Відрізок:").pack(side="left")
        shot = tk.StringVar(value="1")
        ttk.Spinbox(row, from_=1, to=len(plan.segments), textvariable=shot, width=5).pack(side="left", padx=6)
        view = tk.Text(win, height=14, width=90, wrap="word")
        view.pack(fill="both", expand=True, padx=10, pady=8)

        def current() -> int:
            try:
                return min(max(int(shot.get()), 1), len(plan.segments))
            except (ValueError, tk.TclError):
                return 1

        def refresh(*_) -> None:
            view.delete("1.0", "end")
            view.insert("1.0", plan.segments[current() - 1].prompt)

        def copy(advance: bool) -> None:
            self.copy_to_clipboard(plan.segments[current() - 1].prompt)
            self.log(f"Скопійовано промпт відрізка {current()}.")
            if advance and current() < len(plan.segments):
                shot.set(str(current() + 1))

        shot.trace_add("write", refresh)
        buttons = ttk.Frame(win)
        buttons.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(buttons, text="Копіювати", command=lambda: copy(False)).pack(side="left")
        ttk.Button(buttons, text="Копіювати і перейти до наступного ▶", command=lambda: copy(True)).pack(
            side="left", padx=6)
        refresh()

    def add_clips(self) -> None:
        """Put the clips you downloaded from Flow into the run; when all are there the video is stitched."""
        folder = self._run_folder()
        if folder is None:
            return
        files = filedialog.askopenfilenames(title="Відео, завантажені з Flow",
                                            filetypes=[("Відео", "*.mp4 *.mov *.webm"), ("Усі файли", "*.*")])
        if not files:
            return
        try:
            filled, remaining = import_clips(folder, list(files), log=self.log)
        except (ValueError, OSError) as exc:
            messagebox.showerror("FlowStudio", str(exc))
            return
        self.last_dir = folder
        if remaining:
            self.log(f"Ще бракує відрізків: {remaining}. Додайте їх пізніше цією ж кнопкою.")
            return
        s = self.collect_settings()
        s.save()
        demo = self.demo.get()
        self.log("Усі відрізки на місці: монтую відео…")
        self._start_worker(lambda: resume_run(s, folder, demo=demo, log=self.log, progress=self.report_progress,
                                              stop=self.stop_event))

    def open_result(self) -> None:
        target = self.last_dir or default_output_root()
        Path(target).mkdir(parents=True, exist_ok=True)
        open_path(Path(target))

    def settings_dialog(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Налаштування")
        s = self.settings
        fields = [
            ("Ключ Gemini API", "gemini_api_key", True),
            ("Модель Gemini", "gemini_model", False),
            ("Запасні моделі Gemini (через кому)", "gemini_fallbacks", False),
            ("Ключ ElevenLabs (для озвучки ElevenLabs)", "elevenlabs_api_key", True),
            ("Кредитів за відрізок 8 с", "credits_per_clip", False),
            ("Безкоштовних кредитів на акаунт за день", "daily_credits", False),
            ("Скільки акаунтів працює одночасно", "parallel_accounts", False),
            ("Пауза між відрізками одного акаунта, с", "pause_seconds", False),
        ]
        vars_: dict = {}
        for r, (label, key, secret) in enumerate(fields):
            ttk.Label(win, text=label).grid(row=r, column=0, sticky="w", padx=10, pady=4)
            vars_[key] = tk.StringVar(value=str(getattr(s, key)))
            ttk.Entry(win, textvariable=vars_[key], width=44, show="*" if secret else "").grid(row=r, column=1, padx=10)

        minimize = tk.BooleanVar(value=s.hide_windows)
        ttk.Checkbutton(win, text="Ховати вікна Chrome (за межі екрана) під час роботи", variable=minimize).grid(
            row=len(fields), column=0, columnspan=2, sticky="w", padx=10, pady=4)

        def save() -> None:
            s.hide_windows = bool(minimize.get())
            for key, var in vars_.items():
                current = getattr(s, key)
                text = var.get().strip()
                if isinstance(current, int):
                    try:
                        setattr(s, key, max(1, int(text)))
                    except ValueError:
                        messagebox.showerror("FlowStudio", f"«{text}» не є числом.")
                        return
                else:
                    setattr(s, key, text)
            s.save()
            self.update_info()
            win.destroy()

        row = len(fields) + 1
        ttk.Button(win, text="Відкрити selectors.json (де на сторінці Flow що шукати)",
                   command=lambda: (load_selectors(), open_path(selectors_path()))).grid(
            row=row, column=0, columnspan=2, pady=6)
        ttk.Button(win, text="Зберегти", command=save).grid(row=row + 1, column=0, columnspan=2, pady=8)

    def on_close(self) -> None:
        try:
            self.collect_settings().save()
        finally:
            self.root.destroy()


def main() -> None:
    App().root.mainloop()


if __name__ == "__main__":
    main()
