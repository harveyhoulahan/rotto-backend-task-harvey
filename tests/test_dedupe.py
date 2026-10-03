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


def test_different_company_needs_near_identical_text():
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 1),
            row("reed:2", "Senior Python Developer", "Globex Ltd", "Manchester", D1_REWORDED, 2)]
    assert dedupe.link(rows) == []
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
    a = row("linkedin:1", "Python Developer", "Acme", "Manchester", D1, 1, embedding=[1.0, 0.0])
    b = row("reed:2", "Software Engineer Python", "Acme", "Manchester", D1_REWORDED, 2, embedding=[0.92, 0.39])
    assert dedupe.text_similarity(a, b) > 0.91
    assert dedupe.is_duplicate(a, b)


def test_incremental_grouping_keeps_existing_canonical():
    rows = [row("reed:9", "Senior Python Developer", "Acme", "Manchester", D1, 1),
            row("linkedin:1", "Senior Python Developer", "Acme", "Manchester", D1_REWORDED, 2, canonical_job_id="reed:9"),
            row("indeed:5", "Senior Python Developer", "Acme", "Manchester", D1, 3)]
    changes = dedupe.link(rows, focus={"indeed:5"})
    assert changes == [("reed:9", "indeed:5")]


def test_normalisers():
    assert dedupe.norm_company("Acme Analytics Ltd.") == dedupe.norm_company("ACME Analytics")
    assert dedupe.norm_title("Senior Python Developer (m/f/d)") == dedupe.norm_title("Sr Python Developer")
    assert dedupe.cosine(dedupe.hashed_vector(D1), dedupe.hashed_vector(D1_REWORDED)) > 0.7
    assert dedupe.hamming(dedupe.simhash64(D1), dedupe.simhash64(D1)) == 0
