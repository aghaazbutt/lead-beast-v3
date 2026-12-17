import zipfile
from uuid import uuid4

from leadbeast.previous.crawl import extract
from leadbeast.previous.keys import (
    BizKey,
    PrevKey,
    clean_name,
    clean_url,
    match,
    parse_status,
    site_key,
)
from leadbeast.previous.sheet import parse, read_rows


# ------------------------------------------------------------------ keys
def test_site_key_ignores_www_and_pages_but_not_shared_hosts():
    assert site_key("https://www.frye-roofing.com/") == "frye-roofing.com"
    assert site_key("http://frye-roofing.com/contact-us") == "frye-roofing.com"
    assert site_key("frye-roofing.com") == "frye-roofing.com"
    # shared hosting: each subdomain is a different business
    assert site_key("https://startowing.systematicitsolutions.com/") == "startowing.systematicitsolutions.com"
    assert site_key("https://deleontowing.systematicitsolutions.com/") != site_key(
        "https://startowing.systematicitsolutions.com/")
    assert site_key("https://aqua-falcon-856019.hostingersite.com/") == "aqua-falcon-856019.hostingersite.com"
    # path platforms: the page path is the site
    assert site_key("https://mysite.localsplash.com/site/adeef5e4/") == "mysite.localsplash.com/site/adeef5e4"
    assert site_key("https://www.encantobookings.com/casita-de-islote") == "encantobookings.com/casita-de-islote"
    assert site_key("") is None and site_key("not a site") is None


def test_clean_name_url_and_status():
    assert clean_name("Homer the Handyman | Las Vegas Handyman") == "Homer the Handyman"
    assert clean_name("Ace Collision Experts <https://docs.google.com/x>") == "Ace Collision Experts"
    assert clean_name("Rashad�s Heating & Cooling LLC") == "Rashad's Heating & Cooling LLC"
    assert clean_url("https://aablewreckerinc.com <https://aablewreckerinc.com/>") == "https://aablewreckerinc.com"
    assert clean_url("www.pinnacleconstructionpnw.com <http://www.pinnacleconstructionpnw.com/>") == \
        "http://www.pinnacleconstructionpnw.com"
    assert clean_url("https://cellularpromobilefix.com/  <https://cellularpromobilefix.com/>") == \
        "https://cellularpromobilefix.com/"
    assert parse_status("In-Active") == "inactive" and parse_status("On-Hold") == "on_hold"
    assert parse_status("on hold") == "on_hold" and parse_status("maybe") is None


def _p(**kw):
    base = {"id": uuid4(), "site": None, "phone": None, "name": "", "city": ""}
    return PrevKey(**(base | kw))


def _b(**kw):
    base = {"id": uuid4(), "site": None, "phones": frozenset(), "name": "", "city": ""}
    return BizKey(**(base | kw))


def test_match_order_website_phone_name_city_linked():
    by_site = _p(site="frye-roofing.com", name="frye roofing")
    by_phone = _p(phone="+19165550100", name="acme")
    by_name = _p(name="joes garage and tire", city="austin")
    linked_biz = uuid4()
    linked = _p(name="something else", business_id=linked_biz)
    bizs = [_b(site="frye-roofing.com"), _b(phones=frozenset({"+19165550100"})),
            _b(name="joes garage and tire", city="austin"), _b(id=linked_biz, site="frye-roofing.com"),
            _b(name="joes garage and tire", city="dallas"), _b(site="other.com")]
    got = match([by_site, by_phone, by_name, linked], bizs)
    assert got[bizs[0].id].previous_id == by_site.id and got[bizs[0].id].how == "website"
    assert got[bizs[1].id].how == "phone"
    assert got[bizs[2].id].how == "name and city"
    assert got[linked_biz].previous_id == linked.id and got[linked_biz].how == "linked"
    assert bizs[4].id not in got and bizs[5].id not in got  # same name other city / unknown site


def test_franchise_domain_alone_is_not_enough():
    prev = _p(site="homewatchcaregivers.com", phone="+17325550100",
              name="homewatch caregivers of monroe township old bridge")
    other_location = _b(site="homewatchcaregivers.com", name="homewatch caregivers of trenton")
    same_location = _b(site="homewatchcaregivers.com", phones=frozenset({"+17325550100"}))
    got = match([prev], [other_location, same_location])
    assert other_location.id not in got and got[same_location.id].how == "website"


def test_shared_host_subdomains_do_not_match_each_other():
    prev = _p(site="startowing.systematicitsolutions.com")
    got = match([prev], [_b(site="deleontowing.systematicitsolutions.com"),
                         _b(site="systematicitsolutions.com")])
    assert got == {}


# ------------------------------------------------------------------ sheet
ROWS = [
    ["am", "Clients", "Website Links", "Status", "Listings Data"],
    ["", "Frye Roofing", "https://frye-roofing.com/", "In-Active", ""],
    ["", "P&B Junk Away & Rentals", "https://pbjunkaway.com/", "On-Hold", "FALSE"],
    ["", "", "", "", ""],
    ["", "EGM Services", "https://egmservicesllc.com/", "In-Active", ""],
    ["", "EGM Services LLC <https://docs.google.com/x>", "https://egmservicesllc.com/", "In-Active", ""],
    ["", "Mystery Co", "https://mystery.com", "Paused?", ""],
]


def test_parse_merges_duplicates_and_reports_problems():
    rows, problems = parse(ROWS)
    assert [r.name for r in rows] == ["Frye Roofing", "P&B Junk Away & Rentals", "EGM Services"]
    assert [r.status for r in rows] == ["inactive", "on_hold", "inactive"]
    assert any("merged" in p for p in problems) and any("Paused?" in p for p in problems)


def test_parse_needs_name_and_status_columns():
    rows, problems = parse([["Website", "Notes"], ["https://x.com", "hi"]])
    assert rows == [] and "could not find" in problems[0]


def _xlsx(path, rows):
    shared = sorted({c for r in rows for c in r if c})
    idx = {s: i for i, s in enumerate(shared)}
    cols = "ABCDE"
    sheet = "".join(
        f'<row r="{n}">' + "".join(f'<c r="{cols[i]}{n}" t="s"><v>{idx[c]}</v></c>' for i, c in enumerate(r) if c)
        + "</row>" for n, r in enumerate(rows, start=1))
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="Dashboard" sheetId="1" '
                                      f'r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>" + "".join(f"<si><t>{s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}</t></si>" for s in shared) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData>{sheet}</sheetData></worksheet>")


def test_reads_xlsx_without_extra_packages(tmp_path):
    p = tmp_path / "list.xlsx"
    _xlsx(p, ROWS[:3])
    rows, problems = parse(read_rows(p))
    assert [(r.name, r.website, r.status) for r in rows] == [
        ("Frye Roofing", "https://frye-roofing.com/", "inactive"),
        ("P&B Junk Away & Rentals", "https://pbjunkaway.com/", "on_hold")]
    assert problems == []


def test_reads_csv(tmp_path):
    p = tmp_path / "list.csv"
    p.write_text("Clients,Website Links,Status\nFrye Roofing,frye-roofing.com,In-Active\n", encoding="utf-8")
    rows, _ = parse(read_rows(p))
    assert rows[0].website == "http://frye-roofing.com" and rows[0].status == "inactive"


# ------------------------------------------------------------------ website reading
LD_PAGE = """<html><head><title>Frye Roofing | Roof Repair</title>
<script type="application/ld+json">{"@context":"https://schema.org","@type":"RoofingContractor",
"name":"Frye Roofing","telephone":"(916) 555-0142","email":"office@frye-roofing.com",
"address":{"@type":"PostalAddress","streetAddress":"12 Oak St","addressLocality":"Sacramento",
"addressRegion":"California","postalCode":"95814-1234"}}</script></head><body>Hi</body></html>"""

TEXT_PAGE = """<html><head><title>Best Towing in Milwaukee</title>
<meta name="description" content="24/7 towing and roadside help"></head>
<body><a href="/contact">Contact</a><p>Call us: 414.555.0199</p>
<p>Email: <a href="mailto:jay@towingnearmemke.com">jay@towingnearmemke.com</a></p>
<footer>Copyright 2025 · 300 W Wells St, Milwaukee, WI 53203</footer></body></html>"""


def test_extract_prefers_structured_data():
    f = extract(LD_PAGE, "https://frye-roofing.com/")
    assert (f.phone, f.email, f.address_line, f.city, f.state, f.postcode, f.trade) == (
        "+19165550142", "office@frye-roofing.com", "12 Oak St", "Sacramento", "CA", "95814", "roofing")


def test_extract_from_links_and_text():
    f = extract(TEXT_PAGE, "https://towingnearmemke.com/")
    assert f.phone == "+14145550199" and f.email == "jay@towingnearmemke.com"
    assert (f.address_line, f.city, f.state, f.postcode) == ("300 W Wells St", "Milwaukee", "WI", "53203")
    assert f.trade == "towing" and f.contact_url == "https://towingnearmemke.com/contact"


def test_extract_flags_parked_and_finds_nothing_made_up():
    f = extract("<html><body>This domain is for sale! Buy this domain today.</body></html>", "https://x.com")
    assert f.ok and "parked" in f.note and f.phone is None and f.city is None and f.trade is None


def test_variants_try_http_www_and_homepage():
    from leadbeast.previous.crawl import variants

    v = variants("https://www.example.com/services/")
    assert "https://example.com/services/" in v and "https://www.example.com/" in v
    assert "http://www.example.com/services/" in v and len(v) <= 6
    assert "https://www.example.com/services/" not in v  # never the original again
    assert variants("https://example.com/")[0] == "https://www.example.com/"
