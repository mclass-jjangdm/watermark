"""PDF 워터마크 제거기 (Windows 데스크톱 앱, tkinter)."""
from __future__ import annotations

import ctypes
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from PIL import Image, ImageDraw, ImageTk

from engine import Candidate, WatermarkDoc

APP_NAME = "PDF 워터마크 제거기"
VERSION = "1.0.0"
FONT = "Malgun Gothic"
CHECK_ON, CHECK_OFF = "☑", "☐"
EMPTY_HINT = "PDF 파일을 열어 주세요. (이 창에 PDF를 끌어 놓아도 열립니다)"


def make_icon(size: int = 256) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 256
    d.rounded_rectangle((40 * s, 16 * s, 216 * s, 240 * s), 18 * s, fill=(255, 255, 255, 255),
                        outline=(40, 90, 170, 255), width=max(1, int(10 * s)))
    for y in (60, 90, 120):
        d.rectangle((66 * s, y * s, 190 * s, (y + 10) * s), fill=(200, 205, 215, 255))
    d.line((50 * s, 210 * s, 206 * s, 90 * s), fill=(220, 50, 50, 255), width=max(2, int(22 * s)))
    return img


class App(tk.Tk):
    def __init__(self, initial: str | None = None):
        super().__init__()
        self.title(APP_NAME)
        # 처음 창은 기존(1180x760)의 두 배의 3분의 2 크기(약 1573x1013). 화면보다 크면 화면 안에 들어오게 줄이고 가운데에 둔다.
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1180 * 4 // 3, sw - 40), min(760 * 4 // 3, sh - 100)
        self.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2 - 20)}")
        self.minsize(900, 560)
        try:
            self._icon = ImageTk.PhotoImage(make_icon(64))
            self.iconphoto(True, self._icon)
        except Exception:
            pass
        self.option_add("*Font", (FONT, 10))
        style = ttk.Style(self)
        for name in ("vista", "winnative", "clam"):
            if name in style.theme_names():
                style.theme_use(name)
                break
        style.configure(".", font=(FONT, 10))
        style.configure("Treeview", rowheight=28)
        style.configure("Accent.TButton", font=(FONT, 11, "bold"), padding=(14, 8))

        self.wd: WatermarkDoc | None = None
        self.checked: set[str] = set()
        self.cand_by_id: dict[str, Candidate] = {}
        self.page = 0
        self._photo = None
        self._q: queue.Queue = queue.Queue()
        self._busy = False
        self._resize_job = None

        self._build()
        self.after(100, self._poll)
        try:
            self._enable_drop()
        except Exception:
            pass
        if initial and os.path.isfile(initial):
            self.after(200, lambda: self.open_file(initial))

    # ------------------------------------------------------------------ UI
    def _build(self):
        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        ttk.Button(top, text="PDF 열기…", command=self.choose_file).pack(side="left")
        self.close_btn = ttk.Button(top, text="파일 닫기", command=self.close_file, state="disabled")
        self.close_btn.pack(side="left", padx=(6, 0))
        self.path_var = tk.StringVar(value=EMPTY_HINT)
        ttk.Label(top, textvariable=self.path_var, foreground="#555").pack(side="left", padx=12)

        # 본문보다 먼저 배치해야 창이 낮아도 저장 버튼 줄이 잘리지 않는다
        bottom = ttk.Frame(self, padding=(10, 8))
        bottom.pack(side="bottom", fill="x")
        self.save_btn = ttk.Button(bottom, text="선택한 워터마크 제거하고 저장…", style="Accent.TButton",
                                   command=self.save, state="disabled")
        self.save_btn.pack(side="right")
        self.progress = ttk.Progressbar(bottom, length=220, maximum=100)
        self.progress.pack(side="left")
        self.status_var = tk.StringVar(value="대기 중")
        ttk.Label(bottom, textvariable=self.status_var).pack(side="left", padx=10)

        body = ttk.PanedWindow(self, orient="horizontal")
        body.pack(fill="both", expand=True, padx=10)

        left = ttk.Frame(body, padding=(0, 0, 8, 0))
        body.add(left, weight=2)
        ttk.Label(left, text="제거할 수 있는 워터마크 후보", font=(FONT, 11, "bold")).pack(anchor="w", pady=(0, 4))
        cols = ("sel", "kind", "detail", "pages", "score")
        box = ttk.Frame(left)
        box.pack(side="top", fill="both", expand=True)
        self.tree = ttk.Treeview(box, columns=cols, show="headings", selectmode="browse")
        for c, t, w, a in (("sel", "제거", 46, "center"), ("kind", "종류", 84, "w"),
                           ("detail", "내용", 210, "w"), ("pages", "페이지", 76, "w"),
                           ("score", "확신도", 54, "center")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor=a, stretch=(c == "detail"))
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")  # 목록보다 먼저 배치해야 창이 좁아져도 잘리지 않는다
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<MouseWheel>", self._on_tree_wheel)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<space>", self._on_space)

        row = ttk.Frame(left)
        row.pack(fill="x", pady=6)
        ttk.Button(row, text="추천 항목 선택", command=self.select_recommended).pack(side="left")
        ttk.Button(row, text="전체 선택", command=lambda: self.set_all(True)).pack(side="left", padx=4)
        ttk.Button(row, text="전체 해제", command=lambda: self.set_all(False)).pack(side="left")

        self.info_var = tk.StringVar(value="")
        ttk.Label(left, textvariable=self.info_var, wraplength=420, justify="left", foreground="#333").pack(
            fill="x", pady=(0, 4))

        right = ttk.Frame(body)
        body.add(right, weight=3)
        bar = ttk.Frame(right)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Button(bar, text="◀", width=3, command=lambda: self.goto(self.page - 1)).pack(side="left")
        self.page_var = tk.StringVar(value="0 / 0")
        ttk.Label(bar, textvariable=self.page_var, width=10, anchor="center").pack(side="left")
        ttk.Button(bar, text="▶", width=3, command=lambda: self.goto(self.page + 1)).pack(side="left")
        self.after_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="제거 결과 미리보기", variable=self.after_var,
                        command=self.refresh_preview).pack(side="left", padx=16)
        self.canvas = tk.Canvas(right, background="#7a7f87", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        # 마우스 휠: 위로 굴리면 이전 쪽, 아래로 굴리면 다음 쪽
        self.canvas.bind("<MouseWheel>", lambda e: self.goto(self.page + (-1 if e.delta > 0 else 1)))
        self.bind("<Left>", lambda e: self.goto(self.page - 1) if self.focus_get() is not self.tree else None)
        self.bind("<Right>", lambda e: self.goto(self.page + 1) if self.focus_get() is not self.tree else None)

    # ------------------------------------------------------------------ 드래그 앤 드롭 (Windows, 추가 의존성 없음)
    def _enable_drop(self):
        if sys.platform != "win32":
            return
        from ctypes import wintypes
        user32, shell32 = ctypes.windll.user32, ctypes.windll.shell32
        WM_DROPFILES, GWL_WNDPROC = 0x0233, -4
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.GetParent.restype = wintypes.HWND
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.SetWindowLongPtrW.restype = ctypes.c_void_p
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.CallWindowProcW.restype = LRESULT
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                           wintypes.WPARAM, wintypes.LPARAM]
        shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragFinish.argtypes = [ctypes.c_void_p]
        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]

        self.update_idletasks()
        hwnd = user32.GetParent(self.winfo_id()) or self.winfo_id()
        old = {}

        def proc(h, msg, wp, lp):
            if msg == WM_DROPFILES:
                n = shell32.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
                files = []
                for i in range(n):
                    buf = ctypes.create_unicode_buffer(1024)
                    shell32.DragQueryFileW(wp, i, buf, 1024)
                    files.append(buf.value)
                shell32.DragFinish(wp)
                self._q.put(("drop", files))  # Tk를 직접 부르면 GIL 충돌로 죽으므로 큐에만 넣고 _poll이 처리한다
                return 0
            return user32.CallWindowProcW(old["p"], h, msg, wp, lp)

        self._wndproc = WNDPROC(proc)  # 참조 유지(GC 방지)
        old["p"] = user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC, ctypes.cast(self._wndproc, ctypes.c_void_p))
        shell32.DragAcceptFiles(hwnd, True)

    def _on_drop(self, files: list[str]):
        if self._busy:
            messagebox.showinfo(APP_NAME, "작업이 끝난 뒤에 다시 시도해 주세요.")
            return
        pdfs = [f for f in files if f.lower().endswith(".pdf") and os.path.isfile(f)]
        if not pdfs:
            messagebox.showwarning(APP_NAME, "PDF 파일만 열 수 있습니다.")
            return
        self.open_file(pdfs[0])

    # ------------------------------------------------------------------ 파일 열기
    def choose_file(self):
        p = filedialog.askopenfilename(title="PDF 선택", filetypes=[("PDF 문서", "*.pdf"), ("모든 파일", "*.*")])
        if p:
            self.open_file(p)

    def open_file(self, path: str):
        if self._busy:
            return
        password = ""
        while True:
            try:
                wd = WatermarkDoc(path, password)
                break
            except PermissionError:
                password = simpledialog.askstring(APP_NAME, "암호가 걸린 문서입니다. 암호를 입력하세요.", show="*", parent=self)
                if password is None:
                    return
            except Exception as e:
                messagebox.showerror(APP_NAME, f"파일을 열 수 없습니다.\n\n{e}")
                return
        self._reset()
        self.wd = wd
        self.path_var.set(path)
        self.goto(0)
        self._run_bg(self._analyze_job, "분석 중…")

    def close_file(self):
        if self._busy or not self.wd:
            return
        self._reset()
        self.path_var.set(EMPTY_HINT)
        self.status_var.set("대기 중")
        self.refresh_preview()

    def _reset(self):
        """열려 있는 문서를 닫고(파일 잠금 해제) 화면의 문서별 상태를 비운다."""
        if self.wd:
            self.wd.close()
        self.wd, self.page = None, 0
        self.checked.clear()
        self.cand_by_id.clear()
        self.tree.delete(*self.tree.get_children())
        self.info_var.set("")
        self.progress.configure(value=0)
        self._update_save_state()

    def _run_bg(self, fn, msg):
        self._busy = True
        self.close_btn.configure(state="disabled")
        self.status_var.set(msg)
        self.progress.configure(value=0)
        threading.Thread(target=fn, daemon=True).start()

    def _progress_cb(self, frac, msg):
        self._q.put(("progress", frac, msg))

    def _analyze_job(self):
        try:
            self.wd.analyze(self._progress_cb)
            self._q.put(("analyzed",))
        except Exception as e:
            self._q.put(("error", f"분석 중 오류가 발생했습니다.\n\n{e}"))

    def _poll(self):
        try:
            while True:
                m = self._q.get_nowait()
                if m[0] == "progress":
                    self.progress.configure(value=m[1] * 100)
                    self.status_var.set(m[2])
                elif m[0] == "drop":
                    self._on_drop(m[1])
                elif m[0] == "analyzed":
                    self._busy = False
                    self._fill_candidates()
                elif m[0] == "saved":
                    self._busy = False
                    self.status_var.set("저장 완료")
                    self.progress.configure(value=100)
                    self._update_save_state()
                    if messagebox.askyesno(APP_NAME, f"저장했습니다.\n\n{m[1]}\n\n저장한 파일이 있는 폴더를 열까요?"):
                        os.startfile(os.path.dirname(m[1]))
                elif m[0] == "error":
                    self._busy = False
                    self.status_var.set("오류")
                    self._update_save_state()
                    messagebox.showerror(APP_NAME, m[1])
        except queue.Empty:
            pass
        self.after(100, self._poll)

    # ------------------------------------------------------------------ 후보 목록
    def _fill_candidates(self):
        cands = self.wd.candidates
        self.cand_by_id = {c.cid: c for c in cands}
        for c in cands:
            self.tree.insert("", "end", iid=c.cid, values=("", c.title, c.detail, self._pages_text(c), c.score))
            if c.default_on:
                self.checked.add(c.cid)
        self._refresh_rows()
        if cands:
            self.status_var.set(f"워터마크 후보 {len(cands)}개를 찾았습니다. 지울 항목을 체크하세요.")
            self.tree.selection_set(cands[0].cid)
        else:
            self.status_var.set("워터마크로 보이는 개체를 찾지 못했습니다.")
            self.info_var.set("이 문서에는 제거할 수 있는 텍스트/이미지/스탬프형 워터마크가 감지되지 않았습니다.\n"
                              "(페이지 전체가 한 장의 그림으로 스캔된 문서는 내용 자체에 워터마크가 구워져 있어 제거할 수 없습니다.)")
        self.progress.configure(value=100)
        self._update_save_state()

    @staticmethod
    def _pages_text(c: Candidate) -> str:
        p = c.pages
        if len(p) == 1:
            return f"{p[0] + 1}"
        return f"{p[0] + 1}…{p[-1] + 1} ({len(p)}장)" if p[-1] - p[0] + 1 != len(p) else f"{p[0] + 1}-{p[-1] + 1}"

    def _refresh_rows(self):
        for cid in self.tree.get_children():
            self.tree.set(cid, "sel", CHECK_ON if cid in self.checked else CHECK_OFF)

    def _toggle(self, cid: str):
        self.checked.symmetric_difference_update({cid})
        self._refresh_rows()
        self._update_save_state()
        if self.after_var.get():
            self.refresh_preview()

    def _on_tree_click(self, e):
        if self.tree.identify_region(e.x, e.y) == "cell" and self.tree.identify_column(e.x) == "#1":
            row = self.tree.identify_row(e.y)
            if row:
                self._toggle(row)

    def _on_tree_wheel(self, e):
        self.tree.yview_scroll(-3 if e.delta > 0 else 3, "units")
        return "break"  # 기본 동작(한 줄씩)까지 겹쳐 움직이지 않게

    def _on_space(self, e):
        sel = self.tree.selection()
        if sel:
            self._toggle(sel[0])
        return "break"

    def _on_tree_select(self, _e=None):
        sel = self.tree.selection()
        if not sel:
            return
        c = self.cand_by_id[sel[0]]
        note = "" if c.bbox else "  (화면에서 눈에 보이는 변화는 없음)"
        self.info_var.set(f"판단 근거: {', '.join(c.reasons)}{note}")
        self.goto(c.preview_page)

    def select_recommended(self):
        self.checked = {c.cid for c in self.cand_by_id.values() if c.default_on}
        self._refresh_rows()
        self._update_save_state()
        self.refresh_preview()

    def set_all(self, on: bool):
        self.checked = set(self.cand_by_id) if on else set()
        self._refresh_rows()
        self._update_save_state()
        self.refresh_preview()

    def _update_save_state(self):
        self.save_btn.configure(state="normal" if self.checked and not self._busy else "disabled")
        self.close_btn.configure(state="normal" if self.wd and not self._busy else "disabled")

    # ------------------------------------------------------------------ 미리보기
    def goto(self, pn: int):
        if not self.wd:
            return
        self.page = max(0, min(self.wd.page_count - 1, pn))
        self.refresh_preview()

    def _on_resize(self, _e):
        if self._resize_job:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(120, self.refresh_preview)

    def refresh_preview(self):
        self._resize_job = None
        if not self.wd:
            self.canvas.delete("all")
            self.page_var.set("0 / 0")
            return
        self.page_var.set(f"{self.page + 1} / {self.wd.page_count}")
        cw, ch = max(self.canvas.winfo_width(), 50), max(self.canvas.winfo_height(), 50)
        rect = self.wd.doc[self.page].rect
        zoom = max(0.1, min((cw - 16) / rect.width, (ch - 16) / rect.height))
        remove = [self.cand_by_id[c] for c in self.checked if c in self.cand_by_id] if self.after_var.get() else None
        try:
            img = self.wd.render(self.page, zoom, remove)
        except Exception as e:
            self.status_var.set(f"미리보기 실패: {e}")
            return
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        x0, y0 = (cw - img.width) // 2, (ch - img.height) // 2
        self.canvas.create_image(x0, y0, anchor="nw", image=self._photo)
        if not self.after_var.get():
            sel = self.tree.selection()
            cands = [self.cand_by_id[sel[0]]] if sel else []
            for c in cands:
                if c.bbox and self.page in c.pages:
                    b = c.bbox
                    pad = 3
                    self.canvas.create_rectangle(x0 + b[0] * zoom - pad, y0 + b[1] * zoom - pad,
                                                 x0 + b[2] * zoom + pad, y0 + b[3] * zoom + pad,
                                                 outline="#e11d48", width=2, dash=(5, 3))

    # ------------------------------------------------------------------ 저장
    def save(self):
        if not self.wd or not self.checked or self._busy:
            return
        src = self.wd.path
        base, _ = os.path.splitext(os.path.basename(src))
        out = filedialog.asksaveasfilename(
            title="저장할 PDF 이름", defaultextension=".pdf", initialdir=os.path.dirname(src),
            initialfile=f"{base}_rw.pdf", filetypes=[("PDF 문서", "*.pdf")])
        if not out:
            return
        if os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(src)):
            messagebox.showwarning(APP_NAME, "원본 파일을 덮어쓸 수 없습니다. 다른 이름으로 저장해 주세요.")
            return
        selected = [self.cand_by_id[c] for c in self.cand_by_id if c in self.checked]
        self.save_btn.configure(state="disabled")

        def job():
            try:
                self.wd.save(selected, out, self._progress_cb)
                self._q.put(("saved", out))
            except Exception as e:
                self._q.put(("error", f"저장 중 오류가 발생했습니다.\n\n{e}"))

        self._run_bg(job, "저장 중…")


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    initial = sys.argv[1] if len(sys.argv) > 1 else None
    App(initial).mainloop()


if __name__ == "__main__":
    main()
