import io
import zipfile

from agent import linkedin, master_store as ms, pdf, writer

MD = """# Jane Doe

## Experience

### Acme · Philadelphia, PA
**Product Manager** · 01/2020 to Present
- Led things

## Certifications & Courses (list all)

- AWS Certified Cloud Practitioner, Amazon Web Services
- Course: Claude Code for Product Managers, Product School (May 2026)
- Zuora Revenue 101 Course, Zuora
- In progress, list only once earned: Course: Advanced Pricing, Coursera

## Education

- BS, Somewhere
"""


def test_parse_kind_and_round_trip():
    cs = ms.certs(MD)
    assert [c["kind"] for c in cs] == ["certification", "course", "certification", "course"]
    assert cs[1]["name"] == "Claude Code for Product Managers" and cs[1]["issuer"] == "Product School" and cs[1]["date"] == "May 2026"
    assert cs[3]["status"] == "in_progress"
    assert ms.write_section(MD, "certifications", cs) == MD          # unchanged entries keep their text


def test_switch_kind_writes_prefix_and_marks_stale():
    cs = ms.certs(MD)
    cs[2] = {**cs[2], "kind": "course"}
    new = ms.write_section(MD, "certifications", cs)
    assert "- Course: Zuora Revenue 101 Course, Zuora\n" in new
    assert ms.certs(new)[2]["kind"] == "course"
    assert ms.section_hashes(new) != ms.section_hashes(MD)
    cs[0] = {**cs[0], "kind": "lapsed"}                              # unknown kind falls back to certification
    assert ms.cert_text({"name": "X", "kind": "bogus"}) == "X"


def test_status_and_course_prefix_together():
    t = ms.cert_text({"name": "Advanced Pricing", "issuer": "Coursera", "status": "in_progress", "kind": "course"})
    assert t == "In progress, list only once earned: Course: Advanced Pricing, Coursera"
    assert ms.parse_cert(t)["kind"] == "course"


def test_quick_update_adds_course_and_renames_heading():
    resume = "# Jane\n\n## Certifications\n\n- AWS Certified Cloud Practitioner, Amazon Web Services\n\n## Education\n\n- BS\n"
    old = MD.replace("- Course: Claude Code for Product Managers, Product School (May 2026)\n", "")
    out, notes = ms.quick_update(resume, old, MD)
    assert "## Certifications & Courses" in out
    assert "- Course: Claude Code for Product Managers, Product School" in out
    assert any("Claude Code" in n for n in notes)


def test_writer_allows_courses_heading_and_pdf_two_columns():
    md = "## Summary\nx\n## Experience\nx\n## Skills\nx\n## Certifications & Courses\n- a\n## Education\n- b\n"
    assert not [f for f in writer.structure_findings(md) if "Unexpected section" in f]
    assert '<ul class="two-col">' in pdf.to_html("## Certifications & Courses\n\n- a\n- b\n")
    assert "Course:" in writer.rules(False)


def test_linkedin_courses_section_and_drift():
    items = linkedin.profile(MD, None, "Summary.")["items"]
    secs = [i["section"] for i in items]
    assert "Courses" in secs and secs.index("Courses") > secs.index("Licenses & certifications")
    assert [i["title"] for i in items if i["section"] == "Courses"] == ["Claude Code for Product Managers"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Certifications.csv", "Name,Url,Authority,Started On,Finished On,License Number\n"
                   "Claude Code for Product Managers,,Product School,May 2026,,\n")
        z.writestr("Courses.csv", "Name,Number\nAWS Certified Cloud Practitioner,\nDesign Thinking,DT1\n")
    ex = linkedin.parse_export(buf.getvalue(), "x.zip")
    assert [c["name"] for c in ex["courses"]] == ["AWS Certified Cloud Practitioner", "Design Thinking"]
    d = linkedin.drift(ex, MD, "")
    assert {(t["name"], t["linkedin"], t["master"]) for t in d["type_differs"]} == {
        ("Claude Code for Product Managers", "certification", "course"),
        ("AWS Certified Cloud Practitioner", "course", "certification")}
    assert [c["name"] for c in d["courses_missing_in_master"]] == ["Design Thinking"]
    assert d["certs_missing_in_master"] == [] and d["courses_missing_on_linkedin"] == []
    assert [c["name"] for c in d["certs_missing_on_linkedin"]] == ["Zuora Revenue 101 Course"]
