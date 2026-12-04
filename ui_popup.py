from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
from threading import Thread
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from PIL import Image, ImageDraw
import pystray

from llm_client import Question


log = logging.getLogger(__name__)
TITLE = "工作记账助手"


class Desktop:
    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.icon: pystray.Icon | None = None
        self.modal = False
        self._quiz_window: tk.Toplevel | None = None
        self._quiz_mode: str = ""
        self._busy_timer: str | None = None
        self._busy_bar: ttk.Progressbar | None = None

    def start_tray(self, commands, enqueue) -> None:
        def wrap(fn):
            return lambda icon, menu: enqueue(fn)

        def build_item(entry):
            if entry is None:
                return pystray.Menu.SEPARATOR
            visible = True
            if len(entry) == 3:
                label, action, visible = entry
            else:
                label, action = entry
            if isinstance(action, list):
                return pystray.MenuItem(label, pystray.Menu(*(build_item(child) for child in action)), visible=visible)
            return pystray.MenuItem(label, wrap(action), visible=visible)

        image = Image.new("RGBA", (64, 64))
        painter = ImageDraw.Draw(image)
        painter.rounded_rectangle((4, 4, 59, 59), radius=12, fill="#174b41")
        painter.line([(17, 33), (27, 43), (47, 21)], fill="#ffffff", width=6, joint="curve")
        menu = pystray.Menu(*(build_item(entry) for entry in commands))
        self.icon = pystray.Icon("work-ledger", image, TITLE, menu)
        Thread(target=self.icon.run, name="tray", daemon=True).start()

    def status(self, text: str) -> None:
        if self.icon:
            self.icon.title = f"工作记账 · {text}"[:63]

    def refresh_menu(self) -> None:
        if self.icon:
            self.icon.update_menu()

    def notify(self, title: str, message: str) -> None:
        log.info("%s | %s", title, message.replace("\n", "  "))
        if self.icon and self.icon.visible:
            self.icon.notify(message, title)

    def info(self, title: str, message: str) -> None:
        self.modal = True
        try:
            messagebox.showinfo(title, message, parent=self.root)
        finally:
            self.modal = False

    def ask(self, title: str, prompt: str) -> str | None:
        self.modal = True
        try:
            return simpledialog.askstring(title, prompt, parent=self.root)
        finally:
            self.modal = False

    def redeem_dialog(self, title: str, balance_cents: int, unit: str,
                      presets: list[tuple[str, Decimal]], *, allow_overdraft: bool = False,
                      is_bonus: bool = False, default_note: str = "",
                      minutes_rate: Decimal | None = None) -> tuple[str, str] | None:
        self.modal = True
        result: list[tuple[str, str] | None] = [None]
        window = tk.Toplevel(self.root)
        try:
            window.title(title)
            window.minsize(430, 220)
            window.resizable(False, False)
            window.attributes("-topmost", True)
            panel = ttk.Frame(window, padding=16)
            panel.pack(fill="both", expand=True)

            balance = Decimal(balance_cents) / 100
            balance_color = "#a13525" if balance_cents < 0 else "#174b41"
            suffix = "（待专注补回）" if balance_cents < 0 else ""
            ttk.Label(panel, text=f"当前余额：{balance:.2f} {unit}{suffix}",
                      foreground=balance_color, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(0, 6))
            if is_bonus:
                ttk.Label(panel, text="记录锻炼、白天守门等正向奖励加分，直接计入可用余额。",
                          foreground="#4b5563", wraplength=400, justify="left").pack(anchor="w", pady=(0, 10))
            elif allow_overdraft:
                ttk.Label(panel, text="PC 外刷视频/娱乐超出每日免费额度可在此补扣（建议单日封顶 40 积分），允许余额暂时为负。",
                          foreground="#4b5563", wraplength=400, justify="left").pack(anchor="w", pady=(0, 10))

            amount_var = tk.StringVar()
            note_var = tk.StringVar(value=default_note)
            feedback = ttk.Label(panel, text="", foreground="#a13525", wraplength=400, justify="left")

            def validate_and_close(raw_amount: str, raw_note: str) -> None:
                text = raw_amount.strip()
                try:
                    value = Decimal(text)
                    rounded = value.quantize(Decimal("0.01"))
                except InvalidOperation:
                    feedback.configure(text=f"请输入正数 {unit}（最多两位小数）。")
                    return
                if not value.is_finite() or value <= 0 or rounded != value:
                    feedback.configure(text=f"请输入正数 {unit}（最多两位小数）。")
                    return
                cents = int(value * 100)
                if not is_bonus and not allow_overdraft and cents > balance_cents:
                    feedback.configure(text=f"余额不足，当前可用 {balance:.2f} {unit}。")
                    return
                result[0] = (f"{rounded:f}", raw_note.strip())
                window.destroy()

            if presets:
                section_title = (
                    "快捷加分（点击直接入账）" if is_bonus
                    else "按超时时长一键补扣" if allow_overdraft
                    else "快捷兑换（点击直接扣减）"
                )
                ttk.Label(panel, text=section_title, foreground="#4b5563").pack(anchor="w", pady=(2, 6))
                for name, cost in presets:
                    cost_cents = int(cost * 100)
                    shortfall = Decimal(cost_cents - balance_cents) / 100
                    affordable = is_bonus or allow_overdraft or cost_cents <= balance_cents
                    if is_bonus:
                        label = f"{name}  ·  +{cost:g} {unit}"
                    elif affordable:
                        label = f"{name}  ·  {cost:g} {unit}"
                    else:
                        label = f"{name}  ·  {cost:g} {unit}（差 {shortfall:.2f}）"
                    button = ttk.Button(panel, text=label,
                                        command=lambda c=cost, n=name: validate_and_close(f"{c:f}", n))
                    if not affordable:
                        button.state(["disabled"])
                    button.pack(fill="x", pady=(0, 5))
                ttk.Separator(panel, orient="horizontal").pack(fill="x", pady=(8, 10))

            custom_title = "自定义加分" if is_bonus else "自定义补扣" if allow_overdraft else "自定义兑换"
            ttk.Label(panel, text=custom_title, foreground="#4b5563").pack(anchor="w", pady=(0, 6))
            form = ttk.Frame(panel)
            form.pack(fill="x")
            form.columnconfigure(1, weight=1)
            row = 0

            if not is_bonus and allow_overdraft and minutes_rate is not None and minutes_rate > 0:
                minutes_var = tk.StringVar()
                ttk.Label(form, text="超刷分钟：").grid(row=row, column=0, sticky="w", pady=4, padx=(0, 8))
                min_entry = ttk.Entry(form, textvariable=minutes_var)
                min_entry.grid(row=row, column=1, sticky="ew", pady=4)
                ttk.Label(form, text=f"（{minutes_rate:g} {unit}/小时）", foreground="#4b5563").grid(
                    row=row, column=2, sticky="w", padx=(6, 0))

                def on_minutes(*_):
                    raw = minutes_var.get().strip()
                    if not raw:
                        return
                    try:
                        mins = Decimal(raw)
                    except InvalidOperation:
                        return
                    if mins > 0:
                        calc = (mins * minutes_rate / Decimal(60)).quantize(Decimal("0.01"), ROUND_HALF_UP)
                        if calc > 0:
                            amount_var.set(f"{calc.normalize():f}")
                            note_var.set(f"PC外超刷 {mins:g} 分钟")

                minutes_var.trace_add("write", on_minutes)
                row += 1

            amount_label = f"增加{unit}：" if is_bonus else f"扣减{unit}："
            ttk.Label(form, text=amount_label).grid(row=row, column=0, sticky="w", pady=4, padx=(0, 8))
            amount_entry = ttk.Entry(form, textvariable=amount_var)
            amount_entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
            row += 1

            ttk.Label(form, text="说明备注：").grid(row=row, column=0, sticky="w", pady=4, padx=(0, 8))
            note_entry = ttk.Entry(form, textvariable=note_var)
            note_entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)

            feedback.pack(fill="x", pady=(6, 6))
            buttons = ttk.Frame(panel)
            buttons.pack(fill="x", pady=(4, 0))
            action_text = "确认加分" if is_bonus else "确认补扣" if allow_overdraft else "确认兑换"
            ttk.Button(buttons, text=action_text,
                       command=lambda: validate_and_close(amount_var.get(), note_var.get())).pack(side="right")
            ttk.Button(buttons, text="取消", command=window.destroy).pack(side="right", padx=(0, 8))

            window.bind("<Return>", lambda event: validate_and_close(amount_var.get(), note_var.get()))
            window.bind("<Escape>", lambda event: window.destroy())
            window.protocol("WM_DELETE_WINDOW", window.destroy)
            window.lift()
            window.grab_set()
            amount_entry.focus_force()
            window.wait_window()
            return result[0]
        finally:
            self.modal = False

    def _center_window(self, window: tk.Toplevel, width: int, height: int) -> None:
        screen_w = window.winfo_screenwidth()
        screen_h = window.winfo_screenheight()
        work_h = max(320, screen_h - 64)
        w = max(360, min(width, max(360, screen_w - 64)))
        h = max(140, min(height, max(240, work_h - 48)))
        x = max(0, (screen_w - w) // 2)
        y = max(0, (work_h - h) // 2)
        window.geometry(f"{w}x{h}+{x}+{y}")

    def _cancel_busy_state(self) -> None:
        if self._busy_timer is not None:
            try:
                self.root.after_cancel(self._busy_timer)
            except tk.TclError:
                pass
            self._busy_timer = None
        if self._busy_bar is not None:
            try:
                self._busy_bar.stop()
            except tk.TclError:
                pass
            self._busy_bar = None

    def _prepare_quiz_window(self, title: str, mode: str) -> tk.Toplevel:
        self._cancel_busy_state()
        window = self._quiz_window
        if window is not None and window.winfo_exists():
            window.withdraw()
            for child in window.winfo_children():
                child.destroy()
            for seq in ("<Escape>", "<Return>", "<Control-Return>", "<MouseWheel>"):
                window.unbind(seq)
        else:
            window = tk.Toplevel(self.root)
            window.withdraw()
            self._quiz_window = window
        self._quiz_mode = mode
        window.title(title)
        window.resizable(True, True)
        return window

    def quiz_window_visible(self) -> bool:
        window = self._quiz_window
        if window is None or not window.winfo_exists():
            return False
        try:
            return window.state() != "withdrawn"
        except tk.TclError:
            return False

    def focus_quiz_window(self) -> bool:
        window = self._quiz_window
        if window is None or not window.winfo_exists():
            return False
        window.deiconify()
        try:
            window.state("normal")
        except tk.TclError:
            pass
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()
        return True

    def close_quiz_window(self) -> None:
        self._cancel_busy_state()
        window = self._quiz_window
        self._quiz_window = None
        self._quiz_mode = ""
        if window is not None and window.winfo_exists():
            window.destroy()

    def show_busy(self, title: str, message: str, *, allow_cancel: bool = False, on_cancel=None) -> None:
        window = self._prepare_quiz_window(title, "busy")
        window.resizable(False, False)
        panel = ttk.Frame(window, padding=20)
        panel.pack(fill="both", expand=True)

        footer = ttk.Frame(panel)
        footer.pack(side="bottom", fill="x", pady=(12, 0))
        elapsed_var = tk.StringVar(value="已等待 0 秒")
        ttk.Label(footer, textvariable=elapsed_var, foreground="#6b7280",
                  font=("Microsoft YaHei UI", 9)).pack(side="left")

        def handle_close() -> None:
            if allow_cancel and on_cancel is not None:
                self.close_quiz_window()
                on_cancel()
            elif window.winfo_exists():
                window.withdraw()

        btn_text = "取消" if allow_cancel else "后台等待"
        ttk.Button(footer, text=btn_text, command=handle_close).pack(side="right")

        ttk.Label(panel, text=message, wraplength=420, justify="left",
                  font=("Microsoft YaHei UI", 10)).pack(side="top", fill="x", pady=(0, 12))
        bar = ttk.Progressbar(panel, mode="indeterminate")
        bar.pack(side="top", fill="x")
        bar.start(12)
        self._busy_bar = bar

        seconds = 0

        def tick_elapsed() -> None:
            nonlocal seconds
            if self._quiz_window is not window or not window.winfo_exists() or self._quiz_mode != "busy":
                self._busy_timer = None
                return
            seconds += 1
            elapsed_var.set(f"已等待 {seconds} 秒")
            self._busy_timer = self.root.after(1000, tick_elapsed)

        self._busy_timer = self.root.after(1000, tick_elapsed)
        window.protocol("WM_DELETE_WINDOW", handle_close)
        window.bind("<Escape>", lambda event: handle_close())
        window.update_idletasks()
        width = max(460, window.winfo_reqwidth())
        height = max(155, window.winfo_reqheight())
        window.minsize(width, height)
        self._center_window(window, width, height)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()

    def show_result(self, title: str, message: str) -> None:
        window = self._prepare_quiz_window(title, "result")
        window.resizable(False, False)
        panel = ttk.Frame(window, padding=20)
        panel.pack(fill="both", expand=True)

        footer = ttk.Frame(panel)
        footer.pack(side="bottom", fill="x", pady=(14, 0))
        ttk.Button(footer, text="完成", command=self.close_quiz_window).pack(side="right")

        ttk.Label(panel, text=message, wraplength=460, justify="left",
                  font=("Microsoft YaHei UI", 10)).pack(side="top", fill="both", expand=True)

        window.protocol("WM_DELETE_WINDOW", self.close_quiz_window)
        window.bind("<Escape>", lambda event: self.close_quiz_window())
        window.bind("<Return>", lambda event: self.close_quiz_window())
        window.update_idletasks()
        width = max(460, window.winfo_reqwidth())
        height = max(150, window.winfo_reqheight())
        window.minsize(width, height)
        self._center_window(window, width, height)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()

    def quiz(self, title: str, questions: list[Question], complete, hint: str = "") -> None:
        window = self._prepare_quiz_window(title, "quiz")
        panel = ttk.Frame(window, padding=18)
        panel.pack(fill="both", expand=True)

        submitted = False

        def finish(answers):
            nonlocal submitted
            if submitted:
                return
            submitted = True
            if answers is None:
                self.close_quiz_window()
            complete(answers)

        # Pack bottom footer FIRST so submit/skip buttons can never be clipped by content or resizing.
        footer = ttk.Frame(panel)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Separator(footer, orient="horizontal").pack(fill="x", pady=(0, 10))
        feedback = ttk.Label(footer, text="", foreground="#a13525", wraplength=560, justify="left",
                             font=("Microsoft YaHei UI", 9))
        feedback.pack(fill="x", pady=(0, 6))
        buttons = ttk.Frame(footer)
        buttons.pack(fill="x")
        ttk.Label(buttons, text="Ctrl+Enter 提交 · Esc 跳过", foreground="#6b7280",
                  font=("Microsoft YaHei UI", 9)).pack(side="left")

        editors: list[tk.Text] = []

        def submit():
            answers = [editor.get("1.0", "end-1c").strip() for editor in editors]
            if not any(answers):
                feedback.configure(text="请填写至少一道题，或选择跳过。")
                return
            if any(len(answer) > 2000 for answer in answers):
                feedback.configure(text="每道题的答案最多 2,000 字符。")
                return
            finish(answers)

        ttk.Button(buttons, text="提交答案", command=submit).pack(side="right")
        ttk.Button(buttons, text="跳过", command=lambda: finish(None)).pack(side="right", padx=(0, 8))

        if hint:
            ttk.Label(panel, text=hint, wraplength=560, justify="left", foreground="#4b5563",
                      font=("Microsoft YaHei UI", 9)).pack(side="top", fill="x", pady=(0, 10))

        # Scrollable middle container so long questions never push footer buttons out of view.
        body_outer = ttk.Frame(panel)
        body_outer.pack(side="top", fill="both", expand=True)
        canvas = tk.Canvas(body_outer, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(body_outer, orient="vertical", command=canvas.yview)
        content = ttk.Frame(canvas)
        content_id = canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)

        question_labels: list[ttk.Label] = []
        for index, question in enumerate(questions, start=1):
            label = ttk.Label(content, text=f"{index}. {question['question']}", wraplength=560,
                              justify="left", font=("Microsoft YaHei UI", 10))
            label.pack(fill="x", pady=(0, 6))
            question_labels.append(label)
            editor = tk.Text(content, height=4, width=58, wrap="word", font=("Microsoft YaHei UI", 10), undo=False)
            editor.pack(fill="x", pady=(0, 12))
            editors.append(editor)

        def sync_scroll(*_):
            canvas.configure(scrollregion=canvas.bbox("all"))
            need_scroll = content.winfo_reqheight() > canvas.winfo_height() + 2
            if need_scroll and not scrollbar.winfo_ismapped():
                scrollbar.pack(side="right", fill="y")
            elif not need_scroll and scrollbar.winfo_ismapped():
                scrollbar.pack_forget()

        def on_canvas_configure(event):
            canvas.itemconfigure(content_id, width=event.width)
            wrap = max(320, event.width - 6)
            for label in question_labels:
                label.configure(wraplength=wrap)
            sync_scroll()

        content.bind("<Configure>", sync_scroll)
        canvas.bind("<Configure>", on_canvas_configure)

        def on_mousewheel(event):
            if scrollbar.winfo_ismapped():
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        window.bind("<MouseWheel>", on_mousewheel)
        window.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        window.bind("<Escape>", lambda event: finish(None))
        window.bind("<Control-Return>", lambda event: submit())

        window.update_idletasks()
        screen_w = window.winfo_screenwidth()
        screen_h = window.winfo_screenheight()
        max_h = max(360, screen_h - 140)
        desired_w = max(620, min(max(content.winfo_reqwidth() + 56, 620), screen_w - 80))
        # Calculate full natural height from header + content + footer + panel padding.
        footer_h = footer.winfo_reqheight() + 16
        header_h = 34 if hint else 0
        body_h = content.winfo_reqheight() + 8
        desired_h = min(max_h, max(300, body_h + footer_h + header_h + 44))
        canvas.configure(height=max(120, min(body_h, max_h - footer_h - header_h - 44)))
        window.minsize(560, min(desired_h, 320))
        self._center_window(window, desired_w, desired_h)
        window.deiconify()
        window.attributes("-topmost", True)
        window.lift()
        window.focus_force()
        editors[0].focus_set()

    def stop(self) -> None:
        self.close_quiz_window()
        if self.icon:
            self.icon.stop()
        self.root.destroy()
