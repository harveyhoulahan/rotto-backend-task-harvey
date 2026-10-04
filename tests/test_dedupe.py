from datetime import datetime, timezone
from decimal import Decimal

from crawler import dedupe

D1 = ("Acme Analytics is hiring a Senior Python Developer to join our data platform team in Manchester. "
      "You will design and build pipelines in Python and SQL on AWS, own services end to end, mentor two "
      "engineers and work with product on roadmap. Requirements: five years Python, Postgres, Docker, CI.")
D1_REWORDED = ("Senior Python Developer wanted at Acme Analytics for the Manchester data platform team. "
               "Design and build pipelines in Python and SQL on AWS, own services end to end, mentor two "
               "engineers and work with product on the roadmap. Requirements: five years Python, Postgres, Docker, CI.")
D2 = ("Temporary warehouse operative needed in Leeds for the peak season. Picking, packing and loading. "
      "Shifts Monday to Friday 6am to 2pm. Pay 12.50 per hour, weekly pay. Immediate start. No experience needed.")


def row(i, title, company, location, desc, seen, **extra):
    return {"id": i, "source": i.split(":")[0], "title": title, "company": company, "location": location,
            "description": desc, "simhash": dedupe.simhash64(desc), "canonical_job_id": i,
            "first_seen_at": datetime(2026, 10, seen, tzinfo=timezone.utc), **extra}


def test_same_job_two_boards_links_with_stable_canonical():
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester, England, United Kingdom", D1, 2),
            row("reed:9", "Senior Python Developer", "Acme Analytics Ltd", "Manchester, Lancashire", D1_REWORDED, 1),
            row("indeed:z", "Warehouse Operative", "Northern Logistics", "Leeds LS9", D2, 1)]
    assert dict((i, c) for c, i in dedupe.link(rows)) == {"linkedin:1": "reed:9"}


def test_different_company_needs_near_identical_text_on_the_same_board():
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 1),
            row("linkedin:2", "Senior Python Developer", "Globex Ltd", "Manchester", D1_REWORDED, 2)]
    assert dedupe.link(rows) == []
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 1),
            row("reed:2", "Senior Python Developer", "Globex Ltd", "Manchester", D1_REWORDED, 2)]
    assert dedupe.link(rows) == [("linkedin:1", "reed:2")]
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 1),
            row("reed:2", "Senior Python Developer", "Globex Recruitment", "Manchester", D1, 2)]
    assert dedupe.link(rows) == [("linkedin:1", "reed:2")]


def test_salary_conflict_blocks_link():
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 1,
                salary_min=Decimal(60000), salary_max=Decimal(70000), salary_period="year"),
            row("reed:2", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 2,
                salary_min=Decimal(25000), salary_max=Decimal(28000), salary_period="year")]
    assert dedupe.link(rows) == []


def test_different_city_same_text_not_linked_unless_identical():
    rows = [row("linkedin:1", "Store Manager", "Retail Co", "Leeds", D2, 1),
            row("reed:2", "Store Manager", "Retail Co", "Bristol", D2.replace("Leeds", "Bristol"), 2)]
    assert dedupe.link(rows) == []


def test_embeddings_drive_similarity_when_present():
    a = row("linkedin:1", "Senior Python Developer", "Acme", "Manchester", D1, 1, embedding=[1.0, 0.0])
    b = row("reed:2", "Python Developer (Senior)", "Acme", "Manchester", D1_REWORDED, 2, embedding=[0.92, 0.39])
    assert dedupe.text_similarity(a, b) > 0.91
    assert dedupe.is_duplicate(a, b)
    b["embedding"] = [0.6, 0.8]
    assert not dedupe.is_duplicate(a, b)


def test_template_postings_in_other_towns_or_roles_not_linked():
    rows = [row("reed:1", "Barista", "Costa Coffee", "Leeds, West Yorkshire", D2, 1),
            row("reed:2", "Barista", "Costa Coffee", "Lichfield, Staffordshire", D2, 2),
            row("reed:3", "Barista Maestro", "Costa Coffee", "Leeds, West Yorkshire", D1, 3),
            row("linkedin:4", "Store Manager", "Savers", "Middlesbrough, England", D2, 1),
            row("linkedin:5", "Assistant Manager", "Savers", "Middlesbrough, England", D2, 2),
            row("indeed:6", "Production Operative - Day Shift", "Decora", "Lisburn BT28", D2, 1),
            row("indeed:7", "Production Operative - Night Shift", "Decora", "Lisburn BT28", D2, 2),
            row("indeed:8", "Census Test Field Team Leader (Household) - Cardiff", "Census Test", "Cardiff", D2, 1),
            row("indeed:9", "Census Test Field Officer (Household) - Cardiff", "Census Test", "Cardiff", D2, 2),
            row("reed:10", "Recruitment Consultant", "Reed", "Wolverhampton, West Midlands", D2, 1),
            row("reed:11", "Recruitment Consultant", "Reed", "Leeds, West Yorkshire", D2, 2)]
    assert dedupe.link(rows) == []
    assert dedupe._same_loc({"location": "Stockton-on-Tees TS18 1AB"}, {"location": "Stockton-On-Tees, England, United Kingdom"})
    assert dedupe._same_loc({"location": "Greater Bristol Area, United Kingdom"}, {"location": "Bristol"})
    assert dedupe._same_loc({"location": "Bolton, Lancashire"}, {"location": "Appley Bridge, Lancashire"}) is False


def test_incremental_grouping_keeps_existing_canonical():
    rows = [row("reed:9", "Senior Python Developer", "Acme", "Manchester", D1, 1),
            row("linkedin:1", "Senior Python Developer", "Acme", "Manchester", D1_REWORDED, 2, canonical_job_id="reed:9"),
            row("indeed:5", "Senior Python Developer", "Acme", "Manchester", D1, 3)]
    changes = dedupe.link(rows, focus={"indeed:5"})
    assert changes == [("reed:9", "indeed:5")]


def test_grade_words_separate_vacancies_even_with_identical_text():
    a = row("reed:1", "Data Analyst Associate - no experience necessary", "Newto Training", "United Kingdom", D1, 1, embedding=[1.0, 0.0])
    b = row("reed:2", "Trainee Data Analyst Associate", "Newto Training", "United Kingdom", D1, 2, embedding=[0.99, 0.14])
    assert not dedupe.is_duplicate(a, b)
    b["title"] = "Data Analyst Associate - no experience needed (Remote)"
    assert dedupe.is_duplicate(a, b)
    b["title"] = "Data Analyst Associate - Night Shift"
    assert not dedupe.is_duplicate(a, b)


def test_generic_location_matches_a_town_only_when_its_text_names_it():
    from crawler.dedupe import _same_loc
    desc_pbo = "Cleaner required for a client site in Peterborough. Early shifts."
    desc_remote = "Cleaner roles available nationwide, multiple locations across the UK."
    assert _same_loc({"location": "United Kingdom", "description": desc_pbo}, {"location": "Peterborough"}) is True
    assert _same_loc({"location": "United Kingdom", "description": desc_pbo}, {"location": "Birmingham"}) is False
    assert _same_loc({"location": "England", "description": desc_remote}, {"location": "Birmingham"}) is None
    assert _same_loc({"location": "Glasgow"}, {"location": "England", "description": "x"}) is False
    c = row("indeed:1", "Cleaner", "SBFM", "United Kingdom", desc_pbo * 5, 1, embedding=[1.0, 0.0])
    d = row("indeed:2", "Cleaner", "SBFM", "Birmingham", desc_pbo * 5, 2, embedding=[1.0, 0.0])
    assert not dedupe.is_duplicate(c, d)
    d["location"] = "Peterborough"
    assert dedupe.is_duplicate(c, d)


def test_identical_text_does_not_link_unrelated_titles():
    a = row("reed:1", "Project Management Career Starter", "Newto Training", "United Kingdom", D1, 1, embedding=[1.0, 0.0])
    b = row("reed:2", "Graduate Project Manager", "Newto Training", "United Kingdom", D1, 2, embedding=[0.99, 0.1])
    assert not dedupe.is_duplicate(a, b)
    b["title"] = "Project Management Career Starter (Remote)"
    assert dedupe.is_duplicate(a, b)
    b["title"] = "Bar staff"
    a["title"] = "Kitchen staff"
    assert not dedupe.is_duplicate(a, b)


def test_normalisers():
    assert dedupe.norm_company("Acme Analytics Ltd.") == dedupe.norm_company("ACME Analytics")
    assert dedupe.norm_title("Senior Python Developer (m/f/d)") == dedupe.norm_title("Sr Python Developer")
    assert dedupe.cosine(dedupe.hashed_vector(D1), dedupe.hashed_vector(D1_REWORDED)) > 0.7
    assert dedupe.hamming(dedupe.simhash64(D1), dedupe.simhash64(D1)) == 0


def _row(i, title, company="Thomson Reuters", location="London, England", desc=None):
    text = desc or ("We are hiring an engineer to build search and ranking for legal research products. " * 12)
    return {"id": f"x:{i}", "title": title, "company": company, "location": location, "description": text,
            "salary_min": None, "salary_max": None, "salary_period": None}


def test_seniority_difference_is_not_a_duplicate_even_with_identical_text():
    from crawler.dedupe import decide
    assert decide(_row(1, "Research Engineer"), _row(2, "Senior Research Engineer")) is None
    assert decide(_row(3, "Staff Software Engineer"), _row(4, "Senior Software Engineer")) is None
    assert decide(_row(5, "Research Engineer"), _row(6, "Research Engineer (Remote)")) is not None


def test_nation_level_location_conflicts_with_an_english_town():
    from crawler.dedupe import _same_loc, decide
    assert _same_loc({"location": "Leeds, England"}, {"location": "Scotland, United Kingdom"}) is False
    assert _same_loc({"location": "Glasgow"}, {"location": "Scotland, United Kingdom"}) is not False
    assert _same_loc({"location": "Belfast"}, {"location": "Northern Ireland"}) is not False
    assert _same_loc({"location": "Cardiff, Wales"}, {"location": "Wolverhampton"}) is False
    assert decide(_row(7, "Tax Manager", "Broadgate", "Leeds, England"), _row(8, "Tax Manager", "Broadgate", "Scotland, United Kingdom")) is None


def test_other_board_same_title_and_town_links_across_company_names():
    a = row("indeed:1", "Hotel Kitchen Manager", "Premier Inn", "Enfield EN3 7XY", D2, 1, embedding=[1.0, 0.0])
    b = row("linkedin:2", "Hotel Kitchen Manager", "Whitbread", "Enfield, England, United Kingdom", D2, 2, embedding=[0.88, 0.475])
    assert dedupe.text_similarity(a, b) < 0.94 and dedupe.is_duplicate(a, b)
    same_board = dict(b, id="indeed:3", source="indeed")
    assert not dedupe.is_duplicate(a, same_board)
    other_town = dict(b, location="Bristol, England, United Kingdom")
    assert not dedupe.is_duplicate(a, other_town)
    generic = dict(b, location="United Kingdom", description=D2)
    assert not dedupe.is_duplicate(a, generic) or dedupe._same_loc(a, generic) is True
    reworded_title = dict(b, title="Kitchen Manager")
    assert not dedupe.is_duplicate(a, reworded_title)
