import io
import zipfile
from types import SimpleNamespace

from paperatomy.paper_tools import fitz, handle


def test_local_tools(tmp_path, monkeypatch):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50,80),"We use [1, 3-4].")
        page.insert_text((50,200),"References\n[1] Smith")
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
