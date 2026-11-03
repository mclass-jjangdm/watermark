"""여러 종류의 워터마크가 들어간 테스트 PDF 생성."""
import io
import os
import sys

import pymupdf
from PIL import Image, ImageDraw

out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "synthetic.pdf")

# 스탬프용 소스 페이지 (폼 XObject로 들어감)
stamp = pymupdf.open()
sp = stamp.new_page(width=300, height=100)
sp.insert_text((10, 60), "INTERNAL USE ONLY", fontsize=28, color=(0.8, 0, 0))

img = Image.new("RGBA", (400, 200), (0, 0, 0, 0))
ImageDraw.Draw(img).rectangle((5, 5, 395, 195), outline=(0, 90, 200, 255), width=8)
ImageDraw.Draw(img).text((120, 90), "COMPANY LOGO", fill=(0, 90, 200, 255))
buf = io.BytesIO()
img.save(buf, "PNG")

doc = pymupdf.open()
for i in range(4):
    p = doc.new_page(width=595, height=842)
    p.insert_text((72, 100), f"Chapter {i + 1}: real body text that must survive.", fontsize=14)
    p.insert_text((72, 130), "Second line of the body paragraph.", fontsize=12)
    p.insert_text((72, 800), f"page {i + 1}", fontsize=10)
    # 1) 대각선 반투명 회색 텍스트
    pt = pymupdf.Point(120, 600)
    p.insert_text(pt, "CONFIDENTIAL", fontsize=72, color=(0.6, 0.6, 0.6), fill_opacity=0.3,
                  morph=(pt, pymupdf.Matrix(45)))
    # 2) 폼 XObject 스탬프
    p.show_pdf_page(pymupdf.Rect(300, 20, 580, 90), stamp, 0)
    # 3) 이미지 로고
    p.insert_image(pymupdf.Rect(60, 20, 200, 90), stream=buf.getvalue())
doc.save(out, garbage=3, deflate=True)
print("wrote", out)
