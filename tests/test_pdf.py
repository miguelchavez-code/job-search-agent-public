import pytest

from agent import pdf

from conftest import FIX

HIGHLIGHTS = [{"figure": "$60M+", "label": "signed contracts in presales at Huawei"},
              {"figure": "50+", "label": "billing capabilities delivered"},
              {"figure": "30%", "label": "shorter QA cycles"},
              {"figure": "3M+", "label": "accounts reconciled"}]


@pytest.mark.parametrize("template,budget", [("executive_two_page", 2), ("executive_one_page", 1), ("jakes", 1)])
def test_render_fits_page_budget(tmp_path, template, budget):
    md = (FIX / "master_resume.md").read_text()
    if budget == 1 and template != "jakes":
        # One page templates get a shorter draft from the writer; mimic that here.
        md = md.split("**Amdocs Ecuador**")[0] + "## Education\n- MBA, Imperial College Business School\n"
    out = tmp_path / f"{template}.pdf"
    pages = pdf.render(md, out, template, HIGHLIGHTS)
    assert out.exists() and out.stat().st_size > 5000
    assert 1 <= pages <= budget
