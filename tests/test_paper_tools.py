import io
import zipfile
from types import SimpleNamespace

from paperatomy.paper_tools import fitz, handle


def test_local_tools(tmp_path, monkeypatch):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50,80),"We use [1, 3-4].")
        page.insert_text((50,200),"References\n[1] Smith\n[3] Jones\n[4] Lee")
        doc.save(tmp_path / "sample.pdf")
    out = []
    handler = SimpleNamespace(
        state=SimpleNamespace(report_path=lambda _: tmp_path/"sample.html", pdf_dir=tmp_path),
        _json=lambda data,*args: out.append(data),
        _send=lambda code,data,mime: out.append(data))
    handle(handler,{})
    assert out[-1]["hits"][0]["ids"] == ["1","3","4"]
    assert out[-1]["refs"]["1"] == "Smith"
    handle(handler,dict(action="image",i="0"))
    assert out[-1].startswith(b"\x89PNG")
    monkeypatch.setattr("paperatomy.paper_tools.model",lambda *args:"Evaluation|说明实验设置")
    for mode in ("template","guide"):
        handle(handler,dict(action=mode),mode=="guide")
        with zipfile.ZipFile(io.BytesIO(out[-1])) as z:
            tex = z.read("main.tex").decode()
            assert ("说明实验设置" in tex) == (mode=="guide")
            assert "Smith" not in tex
            assert "references.bib" in z.namelist()
    handle(handler,dict(action="explain",i="0"),True)
    assert out[-1]["text"].startswith("Evaluation")

def test_author_year_and_formula_filter():
    from paperatomy.paper_tools import scan
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40,60), "The range is [1, 2]. Let x = [1]. Values in [0, 1].")
        page.insert_text((40,90), "We follow Smith et al. (2024) and compare [1, 2]. See [99].")
        page.insert_text((40,200), "References\n[1] Smith, A. 2024. Scheduling.\n[2] Jones, B. 2023. Systems.")
        data = scan(doc)
        assert [h["mark"] for h in data["hits"]] == ["Smith et al. (2024", "[1, 2]"]
        assert "Scheduling" in data["refs"]["Smith 2024"]


def test_preview_matches_archive(monkeypatch):
    import base64
    from paperatomy.paper_tools import preview, layout
    monkeypatch.setattr("shutil.which",lambda _:None)
    with fitz.open() as doc:
        doc.new_page()
        data = preview(SimpleNamespace(_json=lambda x:x),layout(doc),"Evaluation|实验")
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(data["archive"]))) as z:
            assert z.read("main.tex").decode() == data["source"]
            assert "Evaluation" in data["source"]
            assert "pdf" not in data
