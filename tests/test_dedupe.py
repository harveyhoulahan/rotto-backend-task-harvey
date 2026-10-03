from datetime import datetime, timezone

from crawler import dedupe

D1 = ("Acme Analytics is hiring a Senior Python Developer to join our data platform team in Manchester. "
      "You will design and build pipelines in Python and SQL on AWS, own services end to end, mentor two "
      "engineers and work with product on roadmap. Requirements: five years Python, Postgres, Docker, CI.")
D1_REWORDED = ("Senior Python Developer wanted at Acme Analytics for the Manchester data platform team. "
               "Design and build pipelines in Python and SQL on AWS, own services end to end, mentor two "
               "engineers and work with product on the roadmap. Requirements: five years Python, Postgres, Docker, CI.")
D2 = ("Temporary warehouse operative needed in Leeds for the peak season. Picking, packing and loading. "
      "Shifts Monday to Friday 6am to 2pm. Pay 12.50 per hour, weekly pay. Immediate start. No experience needed.")


def row(i, title, company, location, desc, seen):
    return {"id": i, "title": title, "company": company, "location": location, "description": desc,
            "simhash": dedupe.simhash64(desc), "canonical_job_id": i,
            "first_seen_at": datetime(2026, 10, seen, tzinfo=timezone.utc)}


def test_same_job_two_boards_links_with_stable_canonical():
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester, England, United Kingdom", D1, 2),
            row("reed:9", "Senior Python Developer", "Acme Analytics Ltd", "Manchester, Lancashire", D1_REWORDED, 1),
            row("indeed:z", "Warehouse Operative", "Northern Logistics", "Leeds LS9", D2, 1)]
    changes = dict((i, c) for c, i in dedupe.link(rows))
    assert changes == {"linkedin:1": "reed:9"}  # earliest first_seen wins; indeed untouched


def test_same_title_different_company_not_linked():
    rows = [row("linkedin:1", "Senior Python Developer", "Acme Analytics", "Manchester", D1, 1),
            row("reed:2", "Senior Python Developer", "Globex Ltd", "Manchester", D1, 2)]
    assert dedupe.link(rows) == []


def test_normalisers():
    assert dedupe.norm_company("Acme Analytics Ltd.") == dedupe.norm_company("ACME Analytics")
    assert dedupe.norm_title("Senior Python Developer (m/f/d)") == "senior python developer"
    a, b = dedupe.hashed_vector(D1), dedupe.hashed_vector(D1_REWORDED)
    assert dedupe.cosine(a, b) > 0.7
    assert dedupe.cosine(a, dedupe.hashed_vector(D2)) < 0.2
    assert dedupe.hamming(dedupe.simhash64(D1), dedupe.simhash64(D1)) == 0
