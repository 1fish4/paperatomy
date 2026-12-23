import re
import unicodedata

from .parse import fitz


def clean(text):
    text = re.sub(r"\s*[´\x60]([aeiouAEIOUı])",r"\1",text).replace("ı","i")
    text = unicodedata.normalize("NFKC", text).replace("\u00ad","")
    text = re.sub(r"([a-zA-Z]+)-[ \t]*\n\s*(?=[a-z])",
                  lambda m: m[1] + ("-" if m[1].lower() in {
                      "non","well","self","time","user","real","multi","data","high","low",
                      "cross","long","short","state","post","end","machine","two"
                  } else ""),text)
    text = re.sub(r"([´‘\x60])([aeiouAEIOU])",r"\2",text)
    return " ".join(text.split())


def sentences(text, limit):
    # Trim only at sentence boundaries. A split equation may leave no usable prose.
    ends = [m.end() for m in re.finditer(r"""[.!?]["’”)]*(?=\s+[A-Z]|\s*$)""", text)
            if not re.search(r"(?:\bet al|\be\.g|\bi\.e|\bFig|\bEq|\bDr)\.$", text[:m.end()])]
    if not ends:
        return ""
    return text[:max((i for i in ends if i <= limit),default=ends[0])]


def visual(page, blocks, b, kind):
    """Keep a small original crop where the source has a clear visual boundary."""
    w,h = page.rect.width,page.rect.height
    x,y,r,bottom = b[:4]
    if kind == "equation":
        area = fitz.Rect(x-3,y-3,r+3,bottom+3)
    else:
        left,right = (w*.09,w*.49) if r < w*.53 else ((w*.51,w*.91) if x>w*.47 else (w*.09,w*.91))
        adjacent = [a for a in blocks if left < (a[0]+a[2])/2 < right and len(a[4])>90 and a!=b]
        if kind=="figure":
            top=max([a[3]+3 for a in adjacent if a[3]<y]+[h*.077])
            area=fitz.Rect(left,top,right,y-2)
        else:
            end=min([a[1]-3 for a in adjacent if a[1]>bottom]+[h*.92])
            area=fitz.Rect(left,bottom+2,right,end)
        if not 45 < area.height < h*.36:
            return None
    if not 20 < area.width < 1000 or not 6 < area.height < 420:
        return None
    pix=page.get_pixmap(matrix=fitz.Matrix(2,2),clip=area)
    if pix.width and pix.height and not pix.is_unicolor:
        return pix.tobytes("png")


def extract(doc, title_fn):
    title = (doc.metadata.get("title") or "").strip()
    author = (doc.metadata.get("author") or "").strip()
    groups = []
    assets = {}
    abstract = False
    started = False
    for i in range(min(16,len(doc))):
        page=doc[i]
        blocks=page.get_text("blocks")
        for b in blocks:
            raw=b[4].strip()
            text=clean(raw)
            if b[6] or not text or (b[1]<page.rect.height*.073 and len(text)<100 and not text.lower().startswith("abstract")) or b[1]>page.rect.height*.93:
                continue
            if not abstract and i<3 and re.match(r"^abstract\b",text,re.I):
                title=title or title_fn(page,b[1])
                if not author:
                    names = [clean(a[4]) for a in blocks if a[3]<b[1] and a[1]>page.rect.height*.1
                             and 5<len(clean(a[4]))<110 and not re.search(r"@|university|institute|http",a[4],re.I)
                             and clean(a[4]) not in title]
                    if len(names)==1 and not re.search(r"[,;]|\\d{4}",names[0]):
                        author=names[0]
                groups=[["Abstract",[]]]
                abstract=started=True
                text=re.sub(r"^abstract[\s:—–.-]*","",text,flags=re.I)
                if not text:
                    continue
            if re.fullmatch(r"(?:\d+\.?\s+)?(?:references|bibliography|acknowledg[e]?ments)",text,re.I):
                break
            if re.match(r"^(?:CCS Concepts|Keywords|Index Terms|ACM Reference Format|[∗†‡*]|arXiv:)",text,re.I):
                continue
            match=re.fullmatch(r"(?:\d{1,2}(?:\.\d+)*|[IVX]+)\.?\s+([A-Z][^.]{2,78})",text)
            if match and (re.match(r"^\d{2,} ",text) or not re.match(r"^(?:[IVX]+|\d{1,2})\b",raw) or "×" in text or
                          re.match(r"^\d+\.\d+\n[A-Z]+$",raw)):
                match=None
            if match or re.fullmatch(r"Introduction|Related Work|Background|Methods?|Results|Discussion|Conclusion[s]?|Experiments",text,re.I):
                groups.append([match[1] if match else text,[]])
                started=True
                continue
            if groups and groups[-1][0]=="Abstract" and groups[-1][1]:
                previous=groups[-1][1][-1]
                if len(previous)>350 and previous.endswith((".","!","?")):
                    continue
            if text==title or re.search(r"@|corresponding author|correspondence to|^proceedings of|copyright|^\d*\s*(?:department|school|university)\b",text,re.I):
                continue
            if not started and i==0 and len(text)>180:
                groups.append(["Introduction",[]])
                started=True
            if not started:
                continue
            kind = ("figure" if re.match(r"^(?:Figure|Fig\.)\s*\d+[:.]",text,re.I)
                    else "table" if re.match(r"^Table\s+\d+[:.]",text,re.I)
                    else "equation" if re.search(r"\(\d+\)$",text) and re.search("[=≤≥∈]",text) and len(text)<100 else None)
            if kind:
                if kind not in assets:
                    png=visual(page,blocks,b,kind)
                    if png:
                        assets[kind]=(png,groups[-1][0],i+1)
                continue
            if len(re.findall(r"[A-Za-z]{3,}",text))<5 or len(text)<40:
                continue
            if len(groups[-1][1])<6:
                groups[-1][1].append(text)
        else:
            continue
        break
    summary=""
    parts=[]
    for name,paragraphs in groups:
        joined=re.sub(r"(?<=[a-z])-\s+(?=[a-z])",""," ".join(paragraphs))
        if name=="Abstract":
            summary=sentences(joined,2200)
        elif len(parts)<6:
            body=sentences(joined,1250 if not parts else 780)
            if body and len(body)>60:
                parts.append((name,body))
    if not summary and not parts:
        return None
    return dict(mode="original",title=title or "Selected passages",author=author[:160],
                abstract=summary,sections=parts,found_abstract=bool(summary),assets=assets)
