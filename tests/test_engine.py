"""엔진 동작 확인: python tests/test_engine.py <input.pdf> [output.pdf]"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

import pymupdf  # noqa: E402

from engine import WatermarkDoc  # noqa: E402

src = sys.argv[1]
dst = sys.argv[2] if len(sys.argv) > 2 else os.path.splitext(src)[0] + "_clean.pdf"

wd = WatermarkDoc(src)
cands = wd.analyze()
for c in cands:
    print(f"{c.cid} [{c.kind}] score={c.score} on={c.default_on} pages={c.pages} bbox={c.bbox}")
    print("   ", c.detail, "|", ", ".join(c.reasons))

sel = [c for c in cands if c.default_on or c.kind == "ink"]
print("선택:", [c.cid for c in sel])
wd.save(sel, dst)
wd.close()

before = pymupdf.open(src)
after = pymupdf.open(dst)
for i in range(len(after)):
    t0, t1 = before[i].get_text(), after[i].get_text()
    print(f"page {i}: text {len(t0)} -> {len(t1)}, watermark text left:",
          "Watermark Remover" in t1, "| annots left:", len(after[i].annot_xrefs()))
    after[i].get_pixmap(dpi=80).save(os.path.join(os.path.dirname(dst), f"after_p{i}.png"))
print("size", os.path.getsize(src), "->", os.path.getsize(dst))
