"""PDF 워터마크 후보 탐지 및 제거 엔진.

페이지 콘텐츠 스트림을 직접 해석해서 텍스트/이미지/폼 XObject/표식(Artifact, OCG)/주석 단위로
"제거 가능한 개체"를 찾고, 사용자가 고른 개체만 스트림에서 도려낸다.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

import pymupdf
from PIL import Image, ImageChops

KEYWORD_RE = re.compile(
    r"water\s*mark|\bdemo\b|draft|\bsample\b|confidential|\btrial\b|evaluation|purchase"
    r"|proprietary|워터마크|대외비|시험판|평가판|www\.|https?://"
    # 본문에도 흔히 쓰는 낱말은 그 낱말만 따로 찍혀 있을 때만 워터마크 문구로 본다
    r"|^\W*(?:견본|샘플|기밀|사본|초안)\s*(?:용|본)?\W*$",
    re.I,
)
_ID_CODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-./]{9,}")
_COPYRIGHT_RE = re.compile(r"©|\(c\)|copyright|all rights reserved", re.I)
_COPYRIGHT_KO_RE = re.compile(r"저작권|무단\s*(전재|복제|복사)")  # 본문 조각과 구분하려고 문장 길이 조건과 함께만 쓴다
LIST_THRESHOLD = 2.0     # 이 점수 이상이면 후보 목록에 표시
BULK_TEXT_CHARS = 150    # 본문에 한 가지 색 글자가 한 쪽에 이만큼 있으면 해설 층 후보
DEFAULT_ON = 3.0          # 이 점수 이상이면 기본 선택

KIND_LABEL = {
    "text": "텍스트",
    "image": "이미지",
    "form": "스탬프(폼)",
    "mc": "레이어/표식",
    "annot": "주석",
    "ink": "색상 요소",
    "line": "머리글·바닥글 선",
}

# --------------------------------------------------------------------------- 토크나이저

_WS = b"\x00\t\n\x0c\r "
_DELIM = b"()<>[]{}/%"
_ESC = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
_NUM_RE = re.compile(rb"^[+-]?(?:\d+\.?\d*|\.\d+)$")


class Tok:
    __slots__ = ("t", "v", "s", "e")

    def __init__(self, t, v, s, e):
        self.t, self.v, self.s, self.e = t, v, s, e


class Op:
    __slots__ = ("name", "args", "start", "end")

    def __init__(self, name, args, start, end):
        self.name, self.args, self.start, self.end = name, args, start, end


class _Lexer:
    def __init__(self, data: bytes):
        self.d = data
        self.i = 0
        self.n = len(data)

    def next(self) -> Optional[Tok]:
        d, n = self.d, self.n
        i = self.i
        while i < n:
            c = d[i]
            if c in _WS:
                i += 1
            elif c == 0x25:
                while i < n and d[i] not in b"\r\n":
                    i += 1
            else:
                break
        if i >= n:
            self.i = n
            return None
        s = i
        c = d[i]
        if c == 0x28:  # (string)
            depth, i, buf = 1, i + 1, bytearray()
            while i < n and depth:
                ch = d[i]
                if ch == 0x5C:
                    i += 1
                    if i >= n:
                        break
                    e = d[i]
                    if e in _ESC:
                        buf.append(_ESC[e])
                        i += 1
                    elif 0x30 <= e <= 0x37:
                        v = k = 0
                        while i < n and k < 3 and 0x30 <= d[i] <= 0x37:
                            v = v * 8 + d[i] - 0x30
                            i += 1
                            k += 1
                        buf.append(v & 255)
                    elif e in b"\r\n":
                        i += 1
                        if e == 13 and i < n and d[i] == 10:
                            i += 1
                    else:
                        buf.append(e)
                        i += 1
                    continue
                if ch == 0x28:
                    depth += 1
                elif ch == 0x29:
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                buf.append(ch)
                i += 1
            self.i = i
            return Tok("str", bytes(buf), s, i)
        if c == 0x3C:
            if i + 1 < n and d[i + 1] == 0x3C:  # << dict >>
                depth, i = 1, i + 2
                while i < n and depth:
                    if d[i : i + 2] == b"<<":
                        depth += 1
                        i += 2
                    elif d[i : i + 2] == b">>":
                        depth -= 1
                        i += 2
                    else:
                        i += 1
                self.i = i
                return Tok("dict", d[s:i], s, i)
            j = d.find(b">", i)
            j = n - 1 if j < 0 else j
            hx = re.sub(rb"[^0-9A-Fa-f]", b"", d[i + 1 : j])
            if len(hx) % 2:
                hx += b"0"
            self.i = j + 1
            return Tok("str", bytes.fromhex(hx.decode()), s, j + 1)
        if c == 0x5B:
            self.i = i + 1
            return Tok("[", None, s, i + 1)
        if c == 0x5D:
            self.i = i + 1
            return Tok("]", None, s, i + 1)
        if c in b"{})>":
            self.i = i + 1
            return Tok("junk", None, s, i + 1)
        if c == 0x2F:  # /Name
            i += 1
            while i < n and d[i] not in _WS and d[i] not in _DELIM:
                i += 1
            raw = d[s + 1 : i]
            raw = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)
            self.i = i
            return Tok("name", raw.decode("latin-1"), s, i)
        while i < n and d[i] not in _WS and d[i] not in _DELIM:
            i += 1
        w = d[s:i]
        self.i = i
        if _NUM_RE.match(w):
            return Tok("num", float(w), s, i)
        return Tok("op", w.decode("latin-1"), s, i)


def parse_ops(data: bytes) -> list[Op]:
    lx = _Lexer(data)
    ops: list[Op] = []
    args: list = []
    arr_stack: list[list] = []
    first = None
    while True:
        tk = lx.next()
        if tk is None:
            break
        if tk.t == "[":
            arr_stack.append([])
            if first is None:
                first = tk.s
            continue
        if tk.t == "]":
            if arr_stack:
                arr = arr_stack.pop()
                t = Tok("arr", arr, 0, tk.e)
                if arr_stack:
                    arr_stack[-1].append(t)
                else:
                    args.append(t)
            continue
        if arr_stack:
            if tk.t in ("str", "num", "name", "dict"):
                arr_stack[-1].append(tk)
            continue
        if tk.t == "op":
            start = first if first is not None else tk.s
            if tk.v == "BI":  # 인라인 이미지: ID 이후 바이너리 건너뛰기
                while True:
                    t2 = lx.next()
                    if t2 is None or (t2.t == "op" and t2.v == "ID"):
                        break
                pos = lx.i if t2 is None else t2.e
                m = re.compile(rb"\sEI(?=[\s]|$)").search(data, pos + 1)
                end = m.end() if m else len(data)
                lx.i = end
                ops.append(Op("BI", [], start, end))
            else:
                ops.append(Op(tk.v, args, start, tk.e))
            args, first = [], None
            continue
        if tk.t in ("num", "name", "str", "dict"):
            if first is None:
                first = tk.s
            args.append(tk)
    return ops


# --------------------------------------------------------------------------- 리소스 해석

_NAME_RE = re.compile(r"\s*/([^\s/<>\[\]()]+)")
_REF_RE = re.compile(r"\s*(\d+)\s+\d+\s+R")
_ANY_RE = re.compile(r"\s*(\[[^\]]*\]|/[^\s/<>\[\]()]+|\([^)]*\)|[^\s/<>\[\]()]+)")


def _unhash(s: str) -> str:
    return re.sub(r"#([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), s)


def _balanced(text: str, i: int) -> int:
    depth, n = 0, len(text)
    while i < n:
        if text.startswith("<<", i):
            depth += 1
            i += 2
        elif text.startswith(">>", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return n


def _parse_name_dict(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    i = text.find("<<")
    if i < 0:
        return out
    i += 2
    n = len(text)
    while i < n:
        m = _NAME_RE.match(text, i)
        if not m:
            if text.startswith(">>", i):
                break
            i += 1
            continue
        name, i = _unhash(m.group(1)), m.end()
        m2 = _REF_RE.match(text, i)
        if m2:
            out[name] = f"{m2.group(1)} 0 R"
            i = m2.end()
            continue
        while i < n and text[i] in " \r\n\t":
            i += 1
        if text.startswith("<<", i):
            j = _balanced(text, i)
            out[name] = text[i:j]
            i = j
            continue
        m3 = _ANY_RE.match(text, i)
        if m3:
            out[name] = m3.group(1)
            i = m3.end()
        else:
            i += 1
    return out


def _xref_of(v: str) -> Optional[int]:
    m = re.fullmatch(r"\s*(\d+)\s+\d+\s+R\s*", v or "")
    return int(m.group(1)) if m else None


def _inline_get(inline: str, key: str):
    """인라인 Resources 딕셔너리 텍스트에서 최상위 키 값을 꺼낸다."""
    m = re.search(r"/" + re.escape(key) + r"(?![^\s/<>\[\]()])", inline)
    if not m:
        return "null", ""
    i = m.end()
    m2 = _REF_RE.match(inline, i)
    if m2:
        return "xref", f"{m2.group(1)} 0 R"
    while i < len(inline) and inline[i].isspace():
        i += 1
    if inline.startswith("<<", i):
        return "dict", inline[i : _balanced(inline, i)]
    return "null", ""


class _FontDec:
    def __init__(self, doc, xref: int):
        sub = doc.xref_get_key(xref, "Subtype")[1].lstrip("/")
        self.type0 = sub == "Type0"
        self.map: dict[int, str] = {}
        self.codelen = 2 if self.type0 else 1
        t, v = doc.xref_get_key(xref, "ToUnicode")
        if t == "xref":
            try:
                data = doc.xref_stream(int(v.split()[0])) or b""
                self._parse_cmap(data.decode("latin-1"))
            except Exception:
                pass

    def _parse_cmap(self, txt: str):
        m = re.search(r"begincodespacerange\s*<([0-9A-Fa-f]+)>", txt)
        if m:
            self.codelen = max(1, len(m.group(1)) // 2)

        def u16(h):
            if len(h) % 2:
                h += "0"
            return bytes.fromhex(h).decode("utf-16-be", "replace")

        for blk in re.findall(r"beginbfchar(.*?)endbfchar", txt, re.S):
            for a, b in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", blk):
                self.map[int(a, 16)] = u16(b)
        for blk in re.findall(r"beginbfrange(.*?)endbfrange", txt, re.S):
            for lo, hi, rest in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(\[[^\]]*\]|<[0-9A-Fa-f]*>)", blk
            ):
                lo, hi = int(lo, 16), int(hi, 16)
                if rest.startswith("["):
                    for k, d in enumerate(re.findall(r"<([0-9A-Fa-f]*)>", rest)):
                        self.map[lo + k] = u16(d)
                else:
                    base = u16(rest[1:-1])
                    if base:
                        for k in range(min(hi - lo + 1, 65536)):
                            self.map[lo + k] = base[:-1] + chr(ord(base[-1]) + k)

    def decode(self, raw: bytes) -> Optional[str]:
        if self.map:
            L = self.codelen
            out = []
            for i in range(0, len(raw) - L + 1, L):
                out.append(self.map.get(int.from_bytes(raw[i : i + L], "big"), ""))
            return "".join(out)
        if self.type0:
            return self._unicode_coded(raw)
        return raw.decode("cp1252", "replace")

    @staticmethod
    def _unicode_coded(raw: bytes) -> Optional[str]:
        """ToUnicode가 없는 Identity-H 글꼴 중 코드가 곧 유니코드인 경우(한글 등)만 읽는다. 아니면 None."""
        if len(raw) < 2 or len(raw) % 2:
            return None
        txt = raw.decode("utf-16-be", "replace")

        def ok(ch):
            o = ord(ch)
            return 0x20 <= o <= 0x7E or 0xAC00 <= o <= 0xD7A3 or 0x3131 <= o <= 0x318E or 0x4E00 <= o <= 0x9FFF                 or 0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF
        wide = sum(1 for ch in txt if ord(ch) >= 0x3000)
        if wide and sum(1 for ch in txt if ok(ch)) >= 0.9 * len(txt):
            return txt
        return None


def _eval_ps_function(code: str, inputs: list, n_out: int) -> Optional[list]:
    """PDF FunctionType 4(PostScript 계산식)를 산술/스택 연산 범위에서만 평가한다. 모르는 연산이 있으면 None."""
    toks = re.findall(r"[{}]|[^\s{}]+", code)
    if not toks or toks[0] != "{":
        return None
    stack = [float(x) for x in inputs]
    try:
        for steps, t in enumerate(toks[1:]):
            if steps > 2000:
                return None
            if t == "}":
                continue
            if re.fullmatch(r"[-+]?(\d+\.?\d*|\.\d+)", t):
                stack.append(float(t))
            elif t in ("add", "sub", "mul", "div"):
                b, a = stack.pop(), stack.pop()
                stack.append(a + b if t == "add" else a - b if t == "sub" else a * b if t == "mul" else a / b)
            elif t == "neg":
                stack.append(-stack.pop())
            elif t == "pop":
                stack.pop()
            elif t == "dup":
                stack.append(stack[-1])
            elif t == "exch":
                stack[-1], stack[-2] = stack[-2], stack[-1]
            elif t == "index":
                k = int(stack.pop())
                stack.append(stack[-1 - k])
            elif t == "copy":
                k = int(stack.pop())
                if k:
                    stack.extend(stack[-k:])
            elif t == "roll":
                j, k = int(stack.pop()), int(stack.pop())
                if k > 0 and j % k:
                    j %= k
                    part = stack[-k:]
                    stack[-k:] = part[-j:] + part[:-j]
            else:
                return None
    except (IndexError, ZeroDivisionError, ValueError):
        return None
    return stack[-n_out:] if len(stack) >= n_out else None


class _Res:
    """페이지/폼의 Resources에서 이름 → 객체를 필요할 때 찾아 준다."""

    def __init__(self, doc, owner_xref: int, cache: dict):
        self.doc, self.cache = doc, cache
        self.res_xref, self.inline = None, None
        x, seen = owner_xref, 0
        while x and seen < 30:
            t, v = doc.xref_get_key(x, "Resources")
            if t == "xref":
                self.res_xref = int(v.split()[0])
                break
            if t == "dict":
                self.inline = v
                break
            t, v = doc.xref_get_key(x, "Parent")
            if t != "xref":
                break
            x, seen = int(v.split()[0]), seen + 1
        self._sub: dict[str, tuple] = {}
        self._memo: dict = {}

    def sub(self, key: str):
        """(이름→값 텍스트 dict, 간접객체번호 또는 None)"""
        if key in self._sub:
            return self._sub[key]
        t, v = "null", ""
        if self.res_xref:
            t, v = self.doc.xref_get_key(self.res_xref, key)
        elif self.inline:
            t, v = _inline_get(self.inline, key)
        owner = None
        if t == "xref":
            owner = int(v.split()[0])
            v = self.doc.xref_object(owner, compressed=True)
        out = (_parse_name_dict(v) if t != "null" and v else {}, owner)
        self._sub[key] = out
        return out

    def font(self, name: str) -> Optional[_FontDec]:
        xr = _xref_of(self.sub("Font")[0].get(name, ""))
        if xr is None:
            return None
        k = ("font", xr)
        if k not in self.cache:
            try:
                self.cache[k] = _FontDec(self.doc, xr)
            except Exception:
                self.cache[k] = None
        return self.cache[k]

    def xobject(self, name: str):
        v = self.sub("XObject")[0].get(name, "")
        xr = _xref_of(v)
        if xr is None:
            return None
        k = ("xo", xr)
        if k not in self.cache:
            self.cache[k] = self.doc.xref_get_key(xr, "Subtype")[1].lstrip("/")
        return xr, self.cache[k]

    def alpha(self, name: str) -> Optional[float]:
        v = self.sub("ExtGState")[0].get(name, "")
        xr = _xref_of(v)
        if xr is not None:
            v = self.doc.xref_object(xr, compressed=True)
        vals = [float(x) for x in re.findall(r"/(?:ca|CA)\s+([\d.]+)", v or "")]
        return min(vals) if vals else None

    def is_spot(self, cs_name: str) -> bool:
        k = ("spot", cs_name)
        if k not in self._memo:
            v = self.sub("ColorSpace")[0].get(cs_name, "")
            xr = _xref_of(v)
            txt = self.doc.xref_object(xr, compressed=True) if xr else v
            spot = bool(re.match(r"\s*\[\s*/(Separation|DeviceN)\b", txt or ""))
            # 검정·CMY 같은 공정색 이름의 Separation은 평범한 인쇄 잉크라 별색 층이 아니다
            if re.match(r"\s*\[\s*/Separation\s*/(Black|Cyan|Magenta|Yellow|All)(?![\w#])", txt or ""):
                spot = False
            self._memo[k] = spot
        return self._memo[k]

    def hue_of(self, rgb, cs_name: Optional[str]) -> Optional[str]:
        """색 이름. 별색은 옅은 농도(틴트)여도 100% 농도 기준으로 판단한다."""
        if cs_name and self.is_spot(cs_name):
            k = ("full", cs_name)
            if k not in self._memo:
                full = self.tint_to_rgb(cs_name, [1.0])
                hue = _hue_name(full) if full else None
                if full is None:  # 변환 함수를 못 읽어도 이름 있는 별색(예: teacher)은 별색으로 다룬다
                    v = self.sub("ColorSpace")[0].get(cs_name, "")
                    xr = _xref_of(v)
                    txt = self.doc.xref_object(xr, compressed=True) if xr else v
                    m = re.match(r"\s*\[\s*/(?:Separation|DeviceN)\s*/?([^\s/\[\]]*)", txt or "")
                    if m and m.group(1) not in ("All", "None", ""):
                        hue = f"별색 {m.group(1)}"
                self._memo[k] = hue
            return self._memo[k]
        return _hue_name(rgb) if rgb else None

    def tint_to_rgb(self, cs_name: str, vals: list) -> Optional[tuple]:
        """Separation(별색) 등 이름 있는 색공간의 값 → 대략의 RGB."""
        doc = self.doc
        v = self.sub("ColorSpace")[0].get(cs_name, "")
        xr = _xref_of(v)
        txt = doc.xref_object(xr, compressed=True) if xr else v
        if re.match(r"\s*\[\s*/ICCBased", txt or ""):
            return _comps_to_rgb(vals)
        m = re.match(r"\s*\[\s*/Separation\s*/[^\s/\[\]]+\s*(?:/[^\s/\[\]]+|\[[^\]]*\]|\d+\s+0\s+R)\s*"
                     r"(\d+\s+0\s+R|<<.*>>)", txt or "", re.S)
        if not m or not vals:
            return None
        try:
            fn = m.group(1)
            if fn.endswith("R"):  # 변환 함수가 간접 객체인 경우
                fx = int(fn.split()[0])
                fn_txt = doc.xref_object(fx, compressed=True)
            else:  # 변환 함수가 색공간 배열 안에 직접 들어 있는 경우
                fn_txt = fn

            def nums(k, dflt):
                mm = re.search(r"/" + k + r"\s*(\[[^\]]*\]|[-\d.]+)", fn_txt)
                got = [float(x) for x in re.findall(r"-?[\d.]+", mm.group(1))] if mm else []
                return got or dflt

            c0, c1 = nums("C0", [0.0]), nums("C1", [1.0])
            n = nums("N", [1.0])[0]
            if re.search(r"/FunctionType\s*4\b", fn_txt) and fn.endswith("R"):  # PostScript 계산식 변환 함수
                n_out = len(nums("Range", [])) // 2
                code = (doc.xref_stream(fx) or b"").decode("latin-1")
                out = _eval_ps_function(code, [min(1.0, max(0.0, vals[0]))], n_out) if n_out else None
                return _comps_to_rgb([min(1.0, max(0.0, x)) for x in out]) if out else None
            if not re.search(r"/FunctionType\s*2\b", fn_txt) or len(c0) != len(c1):
                return None
            t = min(1.0, max(0.0, vals[0])) ** n
            return _comps_to_rgb([a + t * (b - a) for a, b in zip(c0, c1)])
        except Exception:
            return None

    def ocg_name(self, name: str) -> Optional[str]:
        xr = _xref_of(self.sub("Properties")[0].get(name, ""))
        if xr is None:
            return None
        if self.doc.xref_get_key(xr, "Type")[1] == "/OCMD":
            t, v = self.doc.xref_get_key(xr, "OCGs")
            m = re.search(r"(\d+)\s+\d+\s+R", v or "")
            if not m:
                return None
            xr = int(m.group(1))
        t, v = self.doc.xref_get_key(xr, "Name")
        return v if t != "null" else None

    def xobject_target(self, name: str):
        """리소스에서 XObject 항목을 지울 때 쓰는 (xref, key경로)."""
        _, owner = self.sub("XObject")
        if owner is not None:
            return owner, name
        if self.res_xref:
            return self.res_xref, f"XObject/{name}"
        return None


# --------------------------------------------------------------------------- 콘텐츠 해석

_ID = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mul(m, n):
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, e * A + f * C + E, e * B + f * D + F)


@dataclass
class Unit:
    kind: str
    key: tuple
    start: int
    end: int
    text: str = ""
    angle: float = 0.0
    size: float = 0.0
    color: Optional[tuple] = None
    alpha: float = 1.0
    area: float = 0.0
    appended: bool = False
    name: str = ""
    xref: int = 0
    label: str = ""
    target: Optional[tuple] = None
    fb: Optional[int] = None  # None이면 구간 삭제, 정수면 해당 Tr(렌더 모드)로 되돌리는 '투명 처리'
    path: tuple = ()          # 페이지에서 이 개체가 든 폼 XObject까지의 이름 경로 (빈 튜플이면 페이지 본문)
    ry: Optional[float] = None  # 글자 위치의 세로 상대값(0=아래, 1=위)
    rx: Optional[float] = None  # 가로 상대값(0=왼쪽, 1=오른쪽)
    box: Optional[tuple] = None  # 도형이 차지하는 쪽 상대 영역 (x0, y0, x1, y1)


# CMYK 모서리 색(대략적인 SWOP 인쇄색) 사이를 보간해서 RGB로 바꾼다.
_CMY_CORNERS = {
    (0, 0, 0): (255, 255, 255), (1, 0, 0): (0, 174, 239), (0, 1, 0): (236, 0, 140),
    (0, 0, 1): (255, 242, 0), (1, 1, 0): (46, 49, 146), (1, 0, 1): (0, 166, 81),
    (0, 1, 1): (237, 28, 36), (1, 1, 1): (60, 55, 50),
}


def _cmyk_to_rgb(c, m, y, k) -> tuple:
    c, m, y, k = (min(1.0, max(0.0, x)) for x in (c, m, y, k))
    rgb = [0.0, 0.0, 0.0]
    for (a, b, d), col in _CMY_CORNERS.items():
        w = (c if a else 1 - c) * (m if b else 1 - m) * (y if d else 1 - y)
        for i in range(3):
            rgb[i] += w * col[i]
    return tuple((rgb[i] * (1 - k) + (35, 31, 32)[i] * k) / 255 for i in range(3))


def _comps_to_rgb(vals) -> Optional[tuple]:
    if len(vals) == 1:
        return (vals[0],) * 3
    if len(vals) == 3:
        return tuple(vals)
    if len(vals) == 4:
        return _cmyk_to_rgb(*vals)
    return None


def _hue_name(rgb) -> Optional[str]:
    """눈에 띄는 색이면 한글 색 이름, 무채색이면 None."""
    import colorsys

    h, s, v = colorsys.rgb_to_hsv(*rgb)
    if s < 0.3 or v < 0.25:
        return None
    d = h * 360
    for lim, name in ((15, "빨간색"), (45, "주황색"), (70, "노란색"), (150, "초록색"), (185, "청록색"),
                      (255, "파란색"), (300, "보라색"), (345, "분홍색")):
        if d < lim:
            return name
    return "빨간색"


class _St:
    __slots__ = ("ctm", "fill", "alpha", "font", "size", "cs", "tr", "stroke", "scs", "lw")

    def __init__(self):
        self.ctm, self.fill, self.alpha, self.font, self.size = _ID, None, 1.0, None, 0.0
        self.cs, self.tr, self.stroke, self.scs, self.lw = None, 0, None, None, 1.0

    def copy(self):
        s = _St()
        s.ctm, s.fill, s.alpha, s.font, s.size = self.ctm, self.fill, self.alpha, self.font, self.size
        s.cs, s.tr, s.stroke, s.scs, s.lw = self.cs, self.tr, self.stroke, self.scs, self.lw
        return s


def _nums(op: Op) -> list[float]:
    return [a.v for a in op.args if a.t == "num"]


def _axis_deviation(m) -> float:
    ang = math.degrees(math.atan2(m[1], m[0])) if (m[0] or m[1]) else 0.0
    r = abs(ang) % 90
    return min(r, 90 - r)


def _text_of_stream(data: bytes, res: _Res, depth: int = 0) -> tuple[str, float, float, float, str]:
    """폼 XObject 안쪽 텍스트와 대표 각도/투명도/글자크기, 글자 내용 서명(글꼴 해독 실패 시에도 같은 글자면 같음)."""
    texts, ang, alpha, size, sig = [], 0.0, 1.0, 0.0, []
    for u in interpret(data, res, None, page_area=1.0, depth=depth + 1).units:
        if u.kind == "text" and u.key[0] in ("text", "text-raw"):
            sig.append(str(u.key[1]))
        if u.kind in ("text", "form") and u.text:
            texts.append(u.text)
            ang = max(ang, u.angle)
            alpha = min(alpha, u.alpha)
            size = max(size, u.size)
    return " ".join(texts), ang, alpha, size, "".join(sig)


@dataclass
class _Result:
    units: list = field(default_factory=list)


def _floats(text: str) -> list:
    return [float(x) for x in re.findall(r"-?\d*\.?\d+", text or "")]


def _form_area(doc, xref: int, ctm, page_area: float):
    """폼 BBox를 현재 좌표계로 옮겼을 때 페이지에서 차지하는 비율과 (폼 Matrix 적용한) ctm."""
    t, v = doc.xref_get_key(xref, "Matrix")
    mat = _floats(v) if t != "null" else []
    ctm_f = _mul(tuple(mat), ctm) if len(mat) == 6 else ctm
    t, v = doc.xref_get_key(xref, "BBox")
    bb = _floats(v) if t != "null" else []
    if len(bb) != 4 or not page_area:
        return 0.0, ctm_f
    xs, ys = [], []
    for x, y in ((bb[0], bb[1]), (bb[0], bb[3]), (bb[2], bb[1]), (bb[2], bb[3])):
        xs.append(ctm_f[0] * x + ctm_f[2] * y + ctm_f[4])
        ys.append(ctm_f[1] * x + ctm_f[3] * y + ctm_f[5])
    return (max(xs) - min(xs)) * (max(ys) - min(ys)) / page_area, ctm_f


def interpret(data: bytes, res: _Res, boundaries: Optional[list], page_area: float,
              depth: int = 0, flatten: bool = False, path: tuple = (), ctm0=_ID, alpha0: float = 1.0,
              bounds: Optional[tuple] = None) -> _Result:
    """flatten=True면 페이지 크기에 가까운 폼(페이지를 통째로 감싼 폼)은 안쪽까지 풀어서 개별 개체로 본다."""
    doc = res.doc
    out = _Result()
    nested: set = set()
    st = _St()
    st.ctm, st.alpha = ctm0, alpha0
    stack: list[_St] = []
    mc: list[Optional[tuple]] = []
    bt = None
    tm = _ID
    cur = None  # 현재 BT의 누적 상태
    last_ink, last_ink_tr = None, 0
    path_start, clip_pending = None, False
    path_pts, path_cx, path_rect = [], False, None
    last_stream_start = boundaries[-1] if boundaries and len(boundaries) > 1 else None

    def appended(pos: int) -> bool:
        return last_stream_start is not None and pos >= last_stream_start

    for op in parse_ops(data):
        n = op.name
        if n == "q":
            stack.append(st.copy())
        elif n == "Q":
            if stack:
                st = stack.pop()
        elif n == "cm":
            v = _nums(op)
            if len(v) == 6:
                st.ctm = _mul(tuple(v), st.ctm)
        elif n == "gs":
            if op.args and op.args[0].t == "name":
                a = res.alpha(op.args[0].v)
                if a is not None:
                    st.alpha = a
        elif n in ("g", "rg", "k"):
            v = _nums(op)
            st.cs = None
            if n == "g" and len(v) == 1:
                st.fill = (v[0],) * 3
            elif n == "rg" and len(v) == 3:
                st.fill = tuple(v)
            elif n == "k" and len(v) == 4:
                st.fill = _cmyk_to_rgb(*v)
        elif n == "cs":
            st.cs = op.args[0].v if op.args and op.args[0].t == "name" else None
            if st.cs in ("DeviceGray", "DeviceRGB", "DeviceCMYK"):
                st.cs = None
            st.fill = None
        elif n in ("sc", "scn"):
            v = _nums(op)
            rgb = res.tint_to_rgb(st.cs, v) if st.cs else _comps_to_rgb(v)
            if rgb is not None:
                st.fill = tuple(min(1.0, max(0.0, x)) for x in rgb)
        elif n in ("G", "RG", "K"):
            v = _nums(op)
            st.scs = None
            st.stroke = _comps_to_rgb(v) if len(v) in (1, 3, 4) else None
        elif n == "CS":
            st.scs = op.args[0].v if op.args and op.args[0].t == "name" else None
            if st.scs in ("DeviceGray", "DeviceRGB", "DeviceCMYK"):
                st.scs = None
            st.stroke = None
        elif n in ("SC", "SCN"):
            v = _nums(op)
            rgb = res.tint_to_rgb(st.scs, v) if st.scs else _comps_to_rgb(v)
            if rgb is not None:
                st.stroke = tuple(min(1.0, max(0.0, x)) for x in rgb)
        elif n == "w":
            v = _nums(op)
            if v:
                st.lw = abs(v[0])
        elif n in ("m", "l", "c", "v", "y", "re", "h"):
            if path_start is None:
                path_start, path_pts, path_cx, path_rect = op.start, [], False, None
            v = _nums(op)
            c_ = st.ctm
            if n in ("m", "l") and len(v) == 2:
                path_pts.append((c_[0] * v[0] + c_[2] * v[1] + c_[4], c_[1] * v[0] + c_[3] * v[1] + c_[5]))
            elif n == "re" and len(v) == 4 and path_rect is None:
                path_rect = v
            elif n != "h":
                path_cx = True
        elif n in ("W", "W*"):
            clip_pending = True
        elif n in ("S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n"):
            if path_start is not None and not clip_pending and n != "n":
                use_fill = n not in ("S", "s")
                col, scs = (st.fill, st.cs) if use_fill else (st.stroke, st.scs)
                hue = res.hue_of(col, scs)
                if hue is None and n in ("B", "B*", "b", "b*"):
                    hue, scs = res.hue_of(st.stroke, st.scs), st.scs
                if hue:
                    spot = bool(scs and res.is_spot(scs))
                    sx = sy = None
                    sbox = None
                    if bounds and bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                        c_ = st.ctm
                        corners = None
                        if path_rect is not None:
                            qx0, qy0, qw, qh = path_rect
                            corners = [(qx0, qy0), (qx0 + qw, qy0), (qx0, qy0 + qh), (qx0 + qw, qy0 + qh)]
                            corners = [(c_[0] * a + c_[2] * b + c_[4], c_[1] * a + c_[3] * b + c_[5])
                                       for a, b in corners]
                        elif len(path_pts) >= 2:
                            corners = list(path_pts)
                        if corners:
                            bw, bh = bounds[2] - bounds[0], bounds[3] - bounds[1]
                            xs, ys = [p[0] for p in corners], [p[1] for p in corners]
                            sbox = ((min(xs) - bounds[0]) / bw, (min(ys) - bounds[1]) / bh,
                                    (max(xs) - bounds[0]) / bw, (max(ys) - bounds[1]) / bh)
                        if path_rect is not None:
                            qx, qy = path_rect[0] + path_rect[2] / 2, path_rect[1] + path_rect[3] / 2
                            px, py = c_[0] * qx + c_[2] * qy + c_[4], c_[1] * qx + c_[3] * qy + c_[5]
                        elif path_pts:
                            px, py = path_pts[0]
                        else:
                            px = py = None
                        if px is not None:
                            sx = (px - bounds[0]) / (bounds[2] - bounds[0])
                            sy = (py - bounds[1]) / (bounds[3] - bounds[1])
                    out.units.append(Unit("ink", ("ink", hue, spot), path_start, op.end, name="shape",
                                          color=col, appended=appended(path_start), rx=sx, ry=sy,
                                          alpha=st.alpha, box=sbox, label="stroke" if n in ("S", "s") else ""))
            if path_start is not None and not clip_pending and n != "n" and bounds and bounds[2] > bounds[0] \
                    and bounds[3] > bounds[1]:
                # 머리글/바닥글 자리의 얇고 긴 가로줄(선을 긋거나 아주 얇은 사각형을 채운 것)
                pw, ph = bounds[2] - bounds[0], bounds[3] - bounds[1]
                c_ = st.ctm
                line_y = length = None
                if n in ("S", "s") and not path_cx and path_rect is None and len(path_pts) == 2:
                    (x0_, y0_), (x1_, y1_) = path_pts
                    thick = st.lw * math.hypot(c_[0], c_[1])
                    if abs(y1_ - y0_) <= 1.0 and thick <= 2.0:
                        line_y, length = (y0_ + y1_) / 2, abs(x1_ - x0_)
                elif n in ("f", "F", "f*") and not path_cx and not path_pts and path_rect is not None \
                        and abs(c_[1]) < 1e-6 and abs(c_[2]) < 1e-6:
                    rx, ry_, rw, rh = path_rect
                    if abs(rh * c_[3]) <= 1.5:
                        line_y, length = c_[3] * (ry_ + rh / 2) + c_[5], abs(rw * c_[0])
                if line_y is not None and length >= 0.4 * pw:
                    rel = (line_y - bounds[1]) / ph
                    if rel < 0.12 or rel > 0.88:
                        out.units.append(Unit("line", ("line", "위쪽" if rel > 0.5 else "아래쪽"), path_start,
                                              op.end, size=length / pw, ry=rel, color=st.stroke or st.fill,
                                              appended=appended(path_start)))
            path_start, clip_pending = None, False
        elif n == "Tr":
            v = _nums(op)
            if v:
                st.tr = int(v[0])
        elif n in ("Td", "TD", "T*"):
            last_ink = None
            v = _nums(op)
            if n != "T*" and len(v) == 2:
                tm = _mul((1.0, 0.0, 0.0, 1.0, v[0], v[1]), tm)
        elif n == "Tf":
            if op.args and op.args[0].t == "name":
                st.font = op.args[0].v
            v = _nums(op)
            if v:
                st.size = abs(v[-1])
        elif n == "BT":
            last_ink = None
            bt, tm = op.start, _ID
            cur = {"text": [], "raw": [], "angle": None, "size": 0.0, "ok": True}
        elif n == "Tm":
            v = _nums(op)
            last_ink = None
            if len(v) == 6:
                tm = tuple(v)
        elif n in ("Tj", "TJ", "'", '"'):
            if cur is None:
                continue
            if last_ink is not None:  # 앞 글자 바로 뒤에 이어지는 글자라 삭제하면 위치가 밀린다
                last_ink.fb = last_ink.fb if last_ink.fb is not None else last_ink_tr
            last_ink = None
            strs = []
            for a in op.args:
                if a.t == "str":
                    strs.append(a.v)
                elif a.t == "arr":
                    strs.extend(x.v for x in a.v if x.t == "str")
            fd = res.font(st.font) if st.font else None
            shown = []
            for s in strs:
                cur["raw"].append(s)
                dec = fd.decode(s) if fd else s.decode("cp1252", "replace")
                if dec is None:
                    cur["ok"] = False
                else:
                    cur["text"].append(dec)
                    shown.append(dec)
            hue = res.hue_of(st.fill, st.cs)
            if hue and st.tr != 3:
                chars = len("".join(shown).replace(" ", ""))
                spot = bool(st.cs and res.is_spot(st.cs))
                tx = ty = None
                if bounds and bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                    tt = _mul(tm, st.ctm)
                    tx = (tt[4] - bounds[0]) / (bounds[2] - bounds[0])
                    ty = (tt[5] - bounds[1]) / (bounds[3] - bounds[1])
                u = Unit("ink", ("ink", hue, spot), op.start, op.end, text="".join(shown), color=st.fill,
                         size=chars, appended=appended(op.start), rx=tx, ry=ty)
                if n in ("'", '"'):  # 줄 바꿈까지 하는 연산자는 삭제하면 줄이 밀린다
                    u.fb = st.tr
                    last_ink = None
                else:
                    last_ink, last_ink_tr = u, st.tr
                out.units.append(u)
            if cur["angle"] is None:
                total = _mul(tm, st.ctm)
                cur["angle"] = _axis_deviation(total)
                cur["size"] = st.size * math.hypot(total[2], total[3])
                if bounds and bounds[3] > bounds[1]:
                    cur["ry"] = (total[5] - bounds[1]) / (bounds[3] - bounds[1])
        elif n == "ET":
            last_ink = None
            if cur is not None and cur["raw"]:
                txt = "".join(cur["text"]).strip() if cur["ok"] else ""
                if cur["ok"] and not txt:
                    key = None
                elif txt:
                    key = ("text", re.sub(r"\s+", "", txt))
                else:
                    key = ("text-raw", b"".join(cur["raw"]).hex())
                if key:
                    out.units.append(
                        Unit("text", key, bt, op.end, text=txt, angle=cur["angle"] or 0.0,
                             size=cur["size"], color=st.fill, alpha=st.alpha, appended=appended(bt),
                             ry=cur.get("ry"))
                    )
            bt = cur = None
        elif n in ("BDC", "BMC"):
            entry = None
            if n == "BDC" and op.args and op.args[0].t == "name":
                tag = op.args[0].v
                prop = op.args[1] if len(op.args) > 1 else None
                if tag == "Artifact" and prop is not None and prop.t == "dict":
                    if re.search(rb"/Subtype\s*/Watermark", prop.v):
                        entry = (op.start, ("mc", "artifact-watermark"), "Artifact(Watermark)")
                elif tag == "OC" and prop is not None and prop.t == "name":
                    nm = res.ocg_name(prop.v)
                    if nm:
                        entry = (op.start, ("mc", "ocg", nm), f"레이어: {nm}")
            mc.append(entry)
        elif n == "EMC":
            if mc:
                e = mc.pop()
                if e:
                    out.units.append(Unit("mc", e[1], e[0], op.end, text=e[2], label=e[2],
                                          appended=appended(e[0])))
        elif n == "Do":
            if not op.args or op.args[0].t != "name":
                continue
            nm = op.args[0].v
            xo = res.xobject(nm)
            if not xo:
                continue
            xref, sub = xo
            det = abs(st.ctm[0] * st.ctm[3] - st.ctm[1] * st.ctm[2])
            ctm_dev = _axis_deviation(st.ctm)
            tgt = res.xobject_target(nm)
            if sub == "Image":
                g = lambda k: doc.xref_get_key(xref, k)[1]
                ik = ("image-hash", xref)
                if ik not in res.cache:  # 같은 그림인지 크기·길이만으로는 모호하므로 내용 해시도 쓴다
                    try:
                        res.cache[ik] = hashlib.sha1(doc.xref_stream_raw(xref) or b"").hexdigest()[:12]
                    except Exception:
                        res.cache[ik] = ""
                key = ("image", g("Width"), g("Height"), g("Length"), res.cache[ik])
                ix = iy = None
                if bounds and bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                    c_ = st.ctm
                    ix = ((c_[0] + c_[2]) / 2 + c_[4] - bounds[0]) / (bounds[2] - bounds[0])
                    iy = ((c_[1] + c_[3]) / 2 + c_[5] - bounds[1]) / (bounds[3] - bounds[1])
                out.units.append(Unit("image", key, op.start, op.end, alpha=st.alpha, angle=ctm_dev,
                                      area=det / page_area if page_area else 0, appended=appended(op.start),
                                      name=nm, xref=xref, target=tgt, rx=ix, ry=iy,
                                      label=f"이미지 {g('Width')}×{g('Height')}px"))
            elif sub == "Form":
                ratio, ctm_f = _form_area(doc, xref, st.ctm, page_area)
                if flatten and depth < 4 and ratio >= 0.6:  # 페이지를 감싼 폼: 안쪽 개체를 직접 본다
                    try:
                        fdata = doc.xref_stream(xref) or b""
                    except Exception:
                        fdata = b""
                    sub_units = interpret(fdata, _Res(doc, xref, res.cache), None, page_area, depth + 1, True,
                                          path + (nm,), ctm_f, st.alpha, bounds).units
                    out.units.extend(sub_units)
                    nested.update(id(u) for u in sub_units)
                    continue
                ck = ("form-data", xref)
                if ck not in res.cache:
                    try:
                        fdata = doc.xref_stream(xref) or b""
                    except Exception:
                        fdata = b""
                    if depth < 4:
                        ftxt, fang, falpha, fsize, fsig = _text_of_stream(fdata, _Res(doc, xref, res.cache), depth)
                    else:
                        ftxt, fang, falpha, fsize, fsig = "", 0.0, 1.0, 0.0, ""
                    digest = hashlib.sha1(fdata).hexdigest()[:16]
                    if fsig and len(fsig) % 4 == 0:  # 2바이트 글꼴: 공백 글리프(0020)와 자간 조정의 차이는 무시한다
                        fsig = "".join(c for c in (fsig[i:i + 4] for i in range(0, len(fsig), 4)) if c != "0020")
                    if fsig:  # 글자가 든 폼은 스트림 해시 대신 글자 서명으로 묶는다(구간마다 해시가 달라져도 같은 문구)
                        digest = "t" + hashlib.sha1(fsig.encode("utf-8", "ignore")).hexdigest()[:15]
                    res.cache[ck] = (digest, ftxt, fang, falpha, fsize)
                digest, ftxt, fang, falpha, fsize = res.cache[ck]
                fkey = ("form", digest)
                fry = frx = None
                if bounds and bounds[3] > bounds[1] and bounds[2] > bounds[0]:
                    fry = (ctm_f[5] - bounds[1]) / (bounds[3] - bounds[1])
                    frx = (ctm_f[4] - bounds[0]) / (bounds[2] - bounds[0])
                out.units.append(Unit("form", fkey, op.start, op.end, text=ftxt, ry=fry, rx=frx,
                                      angle=max(ctm_dev, fang), size=fsize, alpha=min(st.alpha, falpha),
                                      area=ratio, appended=appended(op.start), name=nm, xref=xref,
                                      target=tgt, label=ftxt or "폼 개체"))
    for u in out.units:
        if id(u) not in nested:
            u.path = path
    return out


# --------------------------------------------------------------------------- 후보/엔진


def _pos_clusters(items, tol: float = 0.02) -> tuple[list, list]:
    """(쪽, 개체) 목록을 위치(rx, ry)가 tol 안으로 같은 것끼리 묶는다. 위치를 모르는 것은 따로 돌려준다."""
    clusters: list[list] = []
    centers: list[tuple] = []
    unknown = []
    for pn, u in items:
        if u.rx is None or u.ry is None:
            unknown.append((pn, u))
            continue
        for i, (cx, cy) in enumerate(centers):
            if abs(u.rx - cx) <= tol and abs(u.ry - cy) <= tol:
                clusters[i].append((pn, u))
                break
        else:
            centers.append((u.rx, u.ry))
            clusters.append([(pn, u)])
    return clusters, unknown


def _region(u) -> str:
    """개체가 놓인 쪽 영역 이름."""
    if u.ry is not None:
        if u.ry > 0.92:
            return "머리글"
        if u.ry < 0.08:
            return "바닥글"
    if u.rx is not None and (u.rx < 0.06 or u.rx > 0.94):
        return "좌우 여백"
    return "본문"


@dataclass
class Candidate:
    cid: str
    kind: str
    title: str
    detail: str
    score: float
    reasons: list
    pages: list
    preview_page: int
    bbox: Optional[tuple] = None  # preview_page 좌표계(pt, 좌상단 원점)
    default_on: bool = False
    answer: bool = False        # 해설·정답 층 후보
    units: dict = field(default_factory=dict)   # page -> [Unit]
    annots: dict = field(default_factory=dict)  # page -> [(index, xref)]


def _cut(data: bytes, ranges) -> bytes:
    """ranges: (시작, 끝, fb). fb가 None이면 구간 삭제, 정수면 투명(Tr 3) 처리 후 Tr 복원."""
    merged = []
    for s, e, fb in sorted((r for r in ranges if r[2] is None), key=lambda r: r[:2]):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e, None])
    for s, e, fb in ranges:
        if fb is not None and not any(ms <= s and e <= me for ms, me, _ in merged):
            merged.append([s, e, fb])
    merged.sort(key=lambda r: r[0])
    buf, pos = bytearray(), 0
    for s, e, fb in merged:
        if s < pos:
            continue
        buf += data[pos:s]
        buf += b"\n" if fb is None else b"3 Tr " + data[s:e] + b" %d Tr\n" % fb
        pos = e
    buf += data[pos:]
    return bytes(buf)


def _resolve_form(doc, page, path: tuple, cache: dict) -> Optional[int]:
    """페이지에서 이름 경로를 따라 내려가 폼 XObject의 xref를 찾는다."""
    res, xref = _Res(doc, page.xref, cache), None
    for nm in path:
        xo = res.xobject(nm)
        if not xo or xo[1] != "Form":
            return None
        xref = xo[0]
        res = _Res(doc, xref, cache)
    return xref


def _clean_page(doc, page, units: list, annots: list, done_forms: set):
    """units가 가리키는 구간을 지운 콘텐츠로 바꾸고(페이지 본문·폼 스트림 모두) 주석을 제거한다.

    done_forms: 이미 고친 폼 xref. 여러 페이지가 같은 폼을 쓰면 한 번만 고쳐야 오프셋이 어긋나지 않는다.
    """
    by_path: dict[tuple, set] = {}
    for u in units:
        by_path.setdefault(u.path, set()).add((u.start, u.end, u.fb))
    cache: dict = {}
    for path, rngs in by_path.items():
        if not path:
            data, _ = _page_data(doc, page)
            new = doc.get_new_xref()
            doc.update_object(new, "<<>>")
            doc.update_stream(new, _cut(data, rngs))
            page.set_contents(new)
            continue
        xr = _resolve_form(doc, page, path, cache)
        if xr is None or xr in done_forms:
            continue
        doc.update_stream(xr, _cut(doc.xref_stream(xr) or b"", rngs))
        done_forms.add(xr)
    for xref in annots:
        _remove_annot(doc, page, xref)


def _page_bounds(doc, page) -> tuple:
    """CropBox(없으면 MediaBox)를 PDF 좌표(아래가 0)로."""
    for key in ("CropBox", "MediaBox"):
        t, v = doc.xref_get_key(page.xref, key)
        f = _floats(v) if t != "null" else []
        if len(f) == 4:
            return (min(f[0], f[2]), min(f[1], f[3]), max(f[0], f[2]), max(f[1], f[3]))
    mb = page.mediabox
    return (mb.x0, mb.y0, mb.x1, mb.y1)


def _remove_annot(doc, page, xref: int):
    t, v = doc.xref_get_key(page.xref, "Annots")
    pat = re.compile(r"\b%d\s+0\s+R\b" % xref)
    if t == "array":
        doc.xref_set_key(page.xref, "Annots", pat.sub("", v))
    elif t == "xref":
        arr = int(v.split()[0])
        doc.update_object(arr, pat.sub("", doc.xref_object(arr, compressed=True)))


def _page_data(doc, page):
    streams = []
    for x in page.get_contents():
        try:
            streams.append(doc.xref_stream(x) or b"")
        except Exception:
            streams.append(b"")
    bounds, pos = [], 0
    for s in streams:
        bounds.append(pos)
        pos += len(s) + 1
    return b"\n".join(streams), bounds


class WatermarkDoc:
    def __init__(self, path: str, password: str = ""):
        self.path = path
        self.password = password
        self.doc = pymupdf.open(path)
        if self.doc.needs_pass and not self.doc.authenticate(password):
            self.doc.close()
            raise PermissionError("password")
        self.candidates: list[Candidate] = []
        self._base_cache: dict = {}

    @property
    def page_count(self) -> int:
        return len(self.doc)

    def close(self):
        self.doc.close()

    # ------------------------------------------------------------------ 분석
    def analyze(self, progress: Optional[Callable[[float, str], None]] = None):
        doc = self.doc
        total = len(doc)
        cache: dict = {}
        groups: dict[tuple, list] = {}
        annot_groups: dict[tuple, list] = {}
        for pn in range(total):
            if progress:
                progress(pn / max(total, 1) * 0.8, f"{pn + 1}/{total} 페이지 분석 중")
            page = doc[pn]
            try:
                data, bounds = _page_data(doc, page)
                pb = _page_bounds(doc, page)
                units = interpret(data, _Res(doc, page.xref, cache), bounds, (pb[2] - pb[0]) * (pb[3] - pb[1]),
                                  flatten=True, bounds=pb).units
            except Exception:
                units = []
            for u in units:
                groups.setdefault(u.key, []).append((pn, u))
            for idx, (xref, *_r) in enumerate(page.annot_xrefs()):
                info = self._annot_info(xref)
                if info:
                    annot_groups.setdefault(info["key"], []).append((pn, idx, xref, info))

        # 마크드 콘텐츠 후보에 완전히 포함되는 단위는 중복 보고하지 않는다.
        mc_ranges: dict[tuple, list] = {}
        for key, items in groups.items():
            if key[0] == "mc":
                for pn, u in items:
                    mc_ranges.setdefault((pn, u.path), []).append((u.start, u.end))

        def inside_mc(pn, u):
            return u.kind != "mc" and any(s <= u.start and u.end <= e for s, e in mc_ranges.get((pn, u.path), ()))

        cands: list[Candidate] = []
        for c in self._answer_candidates(groups, total):
            cands.append(c)

        for key, items in groups.items():
            items = [(pn, u) for pn, u in items if not inside_mc(pn, u)]
            if not items:
                continue
            if key[0] == "ink":  # 같은 색이라는 이유만으로 묶지 않고 역할(글자/도형)·위치 영역으로 나눈다
                sub: dict[tuple, list] = {}
                for pn, u in items:
                    # 별색은 한 장의 인쇄 층이라 글자·도형·위치를 나누지 않고 하나로 묶는다
                    k2 = key + ("mix", "전체") if key[2] else key + (u.name == "shape", _region(u))
                    sub.setdefault(k2, []).append((pn, u))
                for k2, it2 in sub.items():
                    c = self._score_ink(k2, it2, total)
                    if c:
                        cands.append(c)
                continue
            if key[0] == "image":
                clusters, unknown = _pos_clusters(items)
                multi = [c for c in clusters if len({pn for pn, _ in c}) >= 2]
                if multi and (len(multi) > 1 or len(multi[0]) < len(items)):
                    rest = list(unknown) + [x for c in clusters if c not in multi for x in c]
                    for part in multi + ([rest] if rest else []):
                        c = self._score_units(key, part, total)
                        if c:
                            cands.append(c)
                    continue
            c = self._score_units(key, items, total)
            if c:
                cands.append(c)
        for key, items in annot_groups.items():
            c = self._score_annots(key, items, total)
            if c:
                cands.append(c)

        # 이미 다른 후보(워터마크 문구 등)에 통째로 들어 있는 색상 글자 묶음은 중복이라 뺀다
        def covered(c):
            for pn, us in c.units.items():
                spans = [(x.path, x.start, x.end) for o in cands if o is not c and o.kind != "ink"
                         for x in o.units.get(pn, [])]
                if not all(any(p == u.path and s <= u.start and u.end <= e for p, s, e in spans) for u in us):
                    return False
            return True

        cands = [c for c in cands if c.kind != "ink" or not covered(c)]
        cands.sort(key=lambda c: (-c.score, not c.answer, c.pages[0]))  # 같은 점수면 해설 층 후보를 위에
        for i, c in enumerate(cands):
            c.cid = f"c{i}"
        for i, c in enumerate(cands):
            if progress:
                progress(0.8 + 0.2 * i / max(len(cands), 1), "위치 확인 중")
            if c.kind != "annot":
                c.bbox = self._diff_bbox(c)
            else:
                c.bbox = self._annot_bbox(c)
        self.candidates = cands
        if progress:
            progress(1.0, "분석 완료")
        return cands

    @staticmethod
    def _answer_candidates(groups: dict, total: int) -> list:
        """본문에 '답 N'(정답 표기)이 있거나 한 색의 글자가 한 쪽에 많이(해설 분량) 있으면, 그 글자와
        정확히 같은 색의 본문 글자·작은 도형(정답 체크 등)을 하나의 후보로 묶는다. 묶인 개체는 groups에서 뺀다."""
        ink = [(pn, u) for k, items in groups.items() if k[0] == "ink" and not k[2] for pn, u in items]  # 별색 층은 통째로 다룬다

        def ckey(u):
            return tuple(round(x, 2) for x in u.color) if u.color else None

        ans_re = re.compile(r"(정답|답)(\s*[\d,.\-]+)?")
        seeds = {ckey(u) for _pn, u in ink
                 if u.name != "shape" and ckey(u) and _region(u) == "본문" and ans_re.fullmatch(u.text.strip())}
        # 본문에 채도 있는 한 색 글자가 해설만큼 많은 경우(한 쪽짜리 문서처럼 반복 근거가 없어도 잡는다)
        chars_by: dict[tuple, float] = {}
        for pn, u in ink:
            c = ckey(u)
            if u.name != "shape" and c and max(c) - min(c) >= 0.3 and _region(u) == "본문":
                chars_by[(pn, c)] = chars_by.get((pn, c), 0) + u.size
        bulk = {c for (_pn, c), n in chars_by.items() if n >= BULK_TEXT_CHARS} - seeds
        seeds |= bulk
        out: dict[tuple, list] = {}
        for pn, u in ink:
            c = ckey(u)
            # 해설·풀이 메모는 쪽 맨 아래나 머리글 띠에도 적히므로 쪽 안이면 모두 포함한다
            if c not in seeds or (u.ry is not None and not 0 <= u.ry <= 1):
                continue
            if u.name == "shape":
                area = (u.box[2] - u.box[0]) * (u.box[3] - u.box[1]) if u.box else None
                small = area is not None and area <= 0.01
                dot = area is None and _region(u) == "본문"  # 곡선만으로 채운 점
                if _region(u) == "머리글":  # 머리글의 장식 도형은 두고 선과 아주 작은 표시만
                    if not (u.label == "stroke" or (area is not None and area <= 0.0005)):
                        continue
                elif not (u.label == "stroke" or small or dot):
                    continue
            out.setdefault(c, []).append((pn, u))
        if not out:
            return []
        used = {id(u) for items in out.values() for _pn, u in items}
        for key in list(groups):
            if key[0] == "ink":
                groups[key] = [(pn, u) for pn, u in groups[key] if id(u) not in used]
                if not groups[key]:
                    del groups[key]
        cands = []
        for color, items in out.items():
            u0 = items[0][1]
            hue = u0.key[1]
            chars = int(sum(u.size for _, u in items if u.name != "shape"))
            shapes_n = sum(1 for _, u in items if u.name == "shape")
            role = " · ".join(([f"글자 약 {chars}자"] if chars else []) + ([f"도형 {shapes_n}개"] if shapes_n else []))
            first = next((u.text.strip() for _, u in items if ans_re.fullmatch(u.text.strip())), "")
            pages = sorted({pn for pn, _ in items})
            if color in bulk:
                sample = next((u.text.strip() for _, u in items if len(u.text.strip()) >= 4), "")
                detail = f"{hue} · 본문의 해설 분량 {role} · 예) {sample[:20]}"
                score, why = 2.9, "본문에 한 가지 색 글자가 많음 — 해설·정답 층일 가능성"
            else:
                detail = f"{hue} · 정답 표기와 같은 색 {role} · 예) {first}"
                score, why = 2.9, "'답 N' 정답 표기와 같은 색의 글자·체크 표시 — 정답 층일 가능성"
            c = Candidate("", "ink", KIND_LABEL["ink"], detail, score,
                          [why, "워터마크는 아닐 수 있으니 미리보기로 확인하세요"], pages, pages[0], answer=True)
            for pn, u in items:
                c.units.setdefault(pn, []).append(u)
            cands.append(c)
        return cands

    def _score_ink(self, key, items, total) -> Optional[Candidate]:
        """색 글자/도형 묶음. 색만으로는 근거가 안 되므로 위치 일관성·반복·별색·가장자리 같은 증거가 있어야 후보가 된다."""
        _k, hue, spot, shape, region = key
        pages = sorted({pn for pn, _ in items})
        n_pages = len(pages)
        count = len(items)
        mixed = shape == "mix"
        chars = int(sum(u.size for _, u in items if u.name != "shape")) if shape in (False, "mix") else 0
        shapes_n = sum(1 for _, u in items if u.name == "shape")
        if mixed:
            shape = False
            if chars + shapes_n < 3:
                return None
        elif not shape and chars < 3:
            return None
        if shape and region == "본문" and not spot:  # 본문 한가운데의 일반 색 도형은 디자인 요소라 근거에서 제외
            return None
        score, reasons = 0.0, []
        if spot:
            score += 2.0
            reasons.append("별색(스팟 잉크)으로만 인쇄된 층 — 해설·정답 층일 가능성")
        # 여러 쪽의 같은 자리(가로·세로 2% 격자)에 놓였는지
        cells: dict[tuple, set] = {}
        for pn, u in items:
            if u.rx is not None and u.ry is not None:
                cells.setdefault((round(u.rx * 50), round(u.ry * 50)), set()).add(pn)
        best = max((len(v) for v in cells.values()), default=0)
        if best >= 3 and best >= 0.4 * total:
            score += 2.0
            reasons.append(f"{best}개 쪽의 같은 자리에 반복")
        elif best >= 2 and best >= 0.4 * total:
            score += 1.0
            reasons.append(f"{best}개 쪽의 같은 자리에 반복")
        if not shape:
            texts: dict[str, set] = {}
            for pn, u in items:
                t = re.sub(r"\s+", "", u.text)
                if t:
                    texts.setdefault(t, set()).add(pn)
            rep_n = max((len(v) for v in texts.values()), default=0)
            if rep_n >= 3 and rep_n >= 0.4 * total:
                score += 1.5
                reasons.append(f"같은 글자가 {rep_n}개 쪽에 반복")
        if region in ("머리글", "바닥글", "좌우 여백"):
            score += 1.0
            reasons.append(f"{region} 자리")
        cols = [u.color for _, u in items if u.color]
        if cols and sum(1 for c in cols if min(c) >= 0.8) >= 0.6 * len(cols):
            score += 1.0
            reasons.append("옅은 색")
        if score < LIST_THRESHOLD:
            return None
        if mixed:
            role = " · ".join(([f"글자 약 {chars}자"] if chars else []) + ([f"표·선·표시 {shapes_n}개"] if shapes_n else []))
        else:
            role = "도형" if shape else f"글자 약 {chars}자"
        sample = ""
        if not shape:
            first = next((u.text.strip() for _, u in items if u.text.strip() and u.name != "shape"), "")
            sample = f" · 예) {first[:20]}" if first else ""
        kind_txt = hue if hue.startswith("별색") else (f"{hue} 별색" if spot else hue)
        detail = (f"{kind_txt} · {role}{sample}" if mixed else f"{kind_txt} · {region} · {role}({count}곳){sample}")
        c = Candidate("", "ink", KIND_LABEL["ink"], detail, round(min(score, 2.9), 1),
                      reasons + ["워터마크는 아닐 수 있으니 미리보기로 확인하세요"], pages, pages[0])
        for pn, u in items:
            c.units.setdefault(pn, []).append(u)
        return c

    def _score_units(self, key, items, total) -> Optional[Candidate]:
        pages = sorted({pn for pn, _ in items})
        u0 = items[0][1]
        kind = u0.kind
        score, reasons = 0.0, []
        text = u0.text
        if kind == "line":
            avg = sum(u.size for _, u in items) / len(items)
            c = Candidate("", "line", KIND_LABEL["line"],
                          f"{key[1]} 가로줄 · 폭 약 {avg * 100:.0f}% · {len(items)}개", 2.5,
                          ["머리글/바닥글 자리의 얇고 긴 가로줄. 본문 구분선일 수 있으니 미리보기로 확인하세요"],
                          pages, pages[0])
            for pn, u in items:
                c.units.setdefault(pn, []).append(u)
            return c
        if kind == "mc":
            score += 3.0 if key[1] == "artifact-watermark" else 0.0
            if key[1] == "artifact-watermark":
                reasons.append("워터마크로 표시된 개체(Artifact)")
            elif KEYWORD_RE.search(key[2]):
                score += 3.0
                reasons.append("워터마크 계열 레이어 이름")
        if text and KEYWORD_RE.search(text) and len(text) <= 160:
            score += 2.5
            reasons.append("워터마크 계열 문구 포함")
        if any(u.angle >= 5 for _, u in items):
            score += 2.0
            reasons.append("대각선/기울어진 배치")
        min_alpha = min(u.alpha for _, u in items)
        if min_alpha <= 0.15:
            score += 3.5
            reasons.append(f"거의 보이지 않을 만큼 옅음(불투명도 {min_alpha * 100:.0f}%)")
        elif min_alpha < 0.95:
            score += 2.0
            reasons.append("반투명")
        if kind in ("text", "form") and text and len(text) <= 120:
            edge = any(u.ry is not None and (u.ry < 0.08 or u.ry > 0.92) and 0 < u.size <= 10
                       for _, u in items)
            one_token = not re.search(r"\s", text.strip())
            if edge and one_token and _ID_CODE_RE.fullmatch(text.strip()) \
                    and re.search(r"\d", text) and re.search(r"[A-Za-z]", text):
                score += 3.0
                reasons.append("페이지 가장자리의 작은 식별 코드(문서 추적용일 가능성)")
            elif edge and (_COPYRIGHT_RE.search(text) or (len(text.strip()) >= 15 and _COPYRIGHT_KO_RE.search(text))):
                score += 3.0
                reasons.append("페이지 가장자리의 저작권 표기")
        col = u0.color
        if kind == "text" and col:
            if max(col) - min(col) < 0.05 and 0.5 <= col[0] < 0.97:
                score += 1.0
                reasons.append("옅은 회색 글자")
            elif max(col) - min(col) > 0.5:
                score += 0.5
                reasons.append("눈에 띄는 색상")
        repeated = len(pages) >= 2 and len(pages) / total >= 0.6
        if repeated and (kind != "text" or len(text) >= 6):
            score += 2.0 if kind == "form" else 1.5
            reasons.append(f"{len(pages)}개 페이지에서 반복")
        if kind in ("image", "form") and not (repeated and kind == "form"):
            clusters, _unk = _pos_clusters(items)
            best = max((len({pn for pn, _ in c}) for c in clusters), default=0)
            if best >= 3 and best >= 0.25 * total or best >= 2 and best >= 0.6 * total:
                score += 2.0
                reasons.append(f"같은 그림이 {best}개 쪽의 같은 자리에 반복" if kind == "image"
                               else f"같은 개체가 {best}개 쪽의 같은 자리에 반복")
        if any(u.appended for _, u in items):
            score += 1.5
            reasons.append("본문 뒤에 덧붙여진 개체")
        if kind in ("text", "form") and max(u.size for _, u in items) >= 40:
            score += 1.0
            reasons.append("큰 글자")
        if kind == "image" and max(u.area for _, u in items) >= 0.25:
            score += 1.0
            reasons.append("페이지 대부분을 덮음")
        if kind == "image" and score >= DEFAULT_ON and not (
                min_alpha < 0.95 or any(u.angle >= 5 for _, u in items)
                or max(u.area for _, u in items) >= 0.25 or KEYWORD_RE.search(text or "")):
            score = min(score, 2.9)  # 같은 자리 반복·덧붙임만으로는 자동 선택하지 않고, 후보로만 보여 사용자가 고르게 한다
        if kind == "form" and not text:
            score = min(score, 2.5)  # 글자 없는 배경성 폼(그림자 등)은 추천하지 않는다
        if score < LIST_THRESHOLD:
            return None
        if kind == "image":
            detail = u0.label
        elif kind in ("form",):
            detail = u0.label
        elif kind == "mc":
            detail = u0.label
        else:
            detail = text if len(text) <= 80 else text[:77] + "…"
            if not text:
                detail = "(글꼴 정보가 없어 글자를 읽을 수 없음)"
        c = Candidate("", kind, KIND_LABEL[kind], detail, round(score, 1), reasons, pages, pages[0],
                      default_on=score >= DEFAULT_ON)
        for pn, u in items:
            c.units.setdefault(pn, []).append(u)
        return c

    def _annot_info(self, xref: int) -> Optional[dict]:
        doc = self.doc
        sub = doc.xref_get_key(xref, "Subtype")[1].lstrip("/")
        if sub in ("Popup",):
            return None
        obj = doc.xref_object(xref, compressed=True)
        ct, contents = doc.xref_get_key(xref, "Contents")
        if ct == "null":
            contents = ""
        uri = re.search(r"/URI\s*\(([^)]*)\)", obj)
        uri = uri.group(1) if uri else ""
        t, rect = doc.xref_get_key(xref, "Rect")
        nums = [float(x) for x in re.findall(r"-?[\d.]+", rect or "")]
        label = contents or uri or sub
        key = ("annot", sub, label, tuple(round(x) for x in nums))
        return {"key": key, "sub": sub, "label": label, "rect": nums, "uri": uri}

    def _score_annots(self, key, items, total) -> Optional[Candidate]:
        info = items[0][3]
        sub = info["sub"]
        pages = sorted({pn for pn, *_ in items})
        score, reasons = 0.0, []
        if sub == "Watermark":
            score += 4.0
            reasons.append("워터마크 주석")
        if KEYWORD_RE.search(info["label"] or ""):
            score += 2.5
            reasons.append("워터마크 계열 문구/링크")
        if sub in ("Stamp", "FreeText"):
            score += 1.0
            reasons.append("스탬프/텍스트 주석")
        if len(pages) >= 2 and len(pages) / total >= 0.6:
            score += 1.5
            reasons.append(f"{len(pages)}개 페이지에서 반복")
        if score < LIST_THRESHOLD:
            return None
        detail = f"{sub}: {info['label']}"
        c = Candidate("", "annot", KIND_LABEL["annot"], detail[:90], round(score, 1), reasons, pages, pages[0],
                      default_on=score >= DEFAULT_ON)
        for pn, idx, xref, _ in items:
            c.annots.setdefault(pn, []).append((idx, xref))
        return c

    def _annot_bbox(self, c: Candidate):
        try:
            page = self.doc[c.preview_page]
            xref = c.annots[c.preview_page][0][1]
            t, v = self.doc.xref_get_key(xref, "Rect")
            r = pymupdf.Rect(*[float(x) for x in re.findall(r"-?[\d.]+", v)][:4])
            r = (r * page.transformation_matrix).normalize()
            return (r.x0, r.y0, r.x1, r.y1)
        except Exception:
            return None

    # ------------------------------------------------------------------ 렌더링 / 위치 확인
    def _removal_doc_page(self, pn: int, cands: list[Candidate]):
        """pn 페이지만 복사한 임시 문서에서 cands를 지운 뒤 (tmp, page)를 돌려준다."""
        tmp = pymupdf.open()
        tmp.insert_pdf(self.doc, from_page=pn, to_page=pn)
        page = tmp[0]
        units = [u for c in cands for u in c.units.get(pn, [])]
        xrefs = page.annot_xrefs()
        annots = []
        for c in cands:
            for idx, _x in c.annots.get(pn, []):
                if idx < len(xrefs):
                    annots.append(xrefs[idx][0])
        _clean_page(tmp, page, units, annots, set())
        return tmp, page

    def render(self, pn: int, zoom: float, remove: Optional[list[Candidate]] = None,
               via_tmp: bool = False) -> Image.Image:
        remove = [c for c in (remove or []) if pn in c.units or pn in c.annots]
        mat = pymupdf.Matrix(zoom, zoom)
        if remove or via_tmp:
            tmp, page = self._removal_doc_page(pn, remove)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            tmp.close()
        else:
            pix = self.doc[pn].get_pixmap(matrix=mat, alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

    def _diff_bbox(self, c: Candidate):
        pn, z = c.preview_page, 0.6
        try:
            if pn not in self._base_cache:  # 같은 임시 문서 경로로 그려야 렌더링 오차가 차이로 잡히지 않는다
                self._base_cache[pn] = self.render(pn, z, via_tmp=True)
            after = self.render(pn, z, [c])
            diff = ImageChops.difference(self._base_cache[pn], after).convert("L").point(
                lambda v: 255 if v > 2 else 0)
            b = diff.getbbox()
            return tuple(x / z for x in b) if b else None
        except Exception:
            return None

    # ------------------------------------------------------------------ 저장
    def save(self, selected: list[Candidate], out_path: str,
             progress: Optional[Callable[[float, str], None]] = None):
        doc = pymupdf.open(self.path)
        if doc.needs_pass:
            doc.authenticate(self.password)
        pages = sorted({pn for c in selected for pn in list(c.units) + list(c.annots)})
        removed_targets: dict[tuple, set] = {}
        done_forms: set = set()
        for i, pn in enumerate(pages):
            if progress:
                progress(i / max(len(pages), 1) * 0.9, f"{pn + 1} 페이지 처리 중")
            page = doc[pn]
            units, annots = [], []
            xrefs = [a[0] for a in page.annot_xrefs()]
            for c in selected:
                for u in c.units.get(pn, []):
                    units.append(u)
                    if u.kind in ("image", "form") and u.target:
                        removed_targets.setdefault(u.target, set()).add(u.xref)
                for idx, _x in c.annots.get(pn, []):
                    if idx < len(xrefs):
                        annots.append(xrefs[idx])
            _clean_page(doc, page, units, annots, done_forms)
        self._drop_unused_xobjects(doc, removed_targets)
        if progress:
            progress(0.95, "파일 저장 중")
        doc.save(out_path, garbage=3, deflate=True)
        doc.close()
        if progress:
            progress(1.0, "저장 완료")

    def _drop_unused_xobjects(self, doc, targets: dict):
        """지워진 개체가 더 이상 어느 페이지에서도 쓰이지 않으면 리소스 항목도 지운다."""
        if not targets:
            return
        used = set()
        cache: dict = {}

        def scan(data: bytes, res: _Res, depth: int):
            for m in re.finditer(rb"/([^\s/<>\[\]()]+)\s+Do\b", data):
                xo = res.xobject(_unhash(m.group(1).decode("latin-1")))
                if not xo:
                    continue
                first = xo[0] not in used
                used.add(xo[0])
                if xo[1] == "Form" and first and depth < 6:  # 폼 안쪽에서 쓰는 개체도 사용 중으로 본다
                    scan(doc.xref_stream(xo[0]) or b"", _Res(doc, xo[0], cache), depth + 1)

        for pn in range(len(doc)):
            page = doc[pn]
            data, _ = _page_data(doc, page)
            scan(data, _Res(doc, page.xref, cache), 0)
        for (xref, path), xrefs in targets.items():
            if xrefs & used:
                continue
            try:
                doc.xref_set_key(xref, path, "null")
            except Exception:
                pass
