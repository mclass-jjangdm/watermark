"""GUI 스모크 테스트: 열기 → 분석 → 선택 → 저장 → 창 스크린샷."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

from PIL import ImageGrab  # noqa: E402

import app as appmod  # noqa: E402

src = os.path.abspath(sys.argv[1])
shot = sys.argv[2]
out = os.path.join(tempfile.gettempdir(), "smoke_out.pdf")
if os.path.exists(out):
    os.remove(out)

a = appmod.App(src)
state = {"n": 0}


def step():
    state["n"] += 1
    if a.wd and a.wd.candidates and not a._busy and state["n"] > 5:
        if "done" not in state:
            state["done"] = True
            print("rows:", [(a.tree.item(i, "values")) for i in a.tree.get_children()])
            print("checked:", a.checked)
            a.update()
            x, y, w, h = a.winfo_rootx(), a.winfo_rooty(), a.winfo_width(), a.winfo_height()
            ImageGrab.grab((x, y, x + w, y + h)).save(shot)
            a.after_var.set(True)
            a.refresh_preview()
            sel = [a.cand_by_id[c] for c in a.checked]
            import threading
            threading.Thread(target=lambda: a.wd.save(sel, out), daemon=True).start()
        elif os.path.exists(out) and state["n"] > 30:
            print("saved", os.path.getsize(out))
            a.destroy()
            return
    if state["n"] > 400:
        print("timeout")
        a.destroy()
        return
    a.after(100, step)


a.after(300, step)
a.mainloop()
