"""Unit tests for JobTech hit normalization."""

from __future__ import annotations

import unittest

from jobhunter.jobtech import normalize_jobtech_hit


class TestJobTechNormalize(unittest.TestCase):
    def test_missing_apply_url_falls_back_to_webpage_url_and_keeps_email(self):
        hit = {
            "id": "998877",
            "headline": "Junior Drifttekniker",
            "employer": {"name": "Nordic Ops AB"},
            "description": {"text": "Arbeta med Linux och Docker."},
            "workplace_address": {"municipality": "Malmö", "region": "Skåne län"},
            "application_details": {"url": None, "email": "jobs@example.com"},
            "webpage_url": "https://arbetsformedlingen.se/platsbanken/annonser/998877",
            "application_deadline": "2027-01-31T23:59:59",
            "publication_date": "2026-12-19T08:00:00",
            "driving_license_required": False,
            "driving_license": [{"label": "B"}],
            "must_have": {
                "languages": [{"label": "Engelska"}],
                "skills": [{"label": "Linux"}],
            },
        }
        ad = normalize_jobtech_hit(hit)
        self.assertEqual(ad.external_id, "998877")
        self.assertEqual(ad.apply_url, hit["webpage_url"])
        self.assertEqual(ad.webpage_url, hit["webpage_url"])
        self.assertEqual(ad.application_email, "jobs@example.com")
        self.assertEqual(ad.application_deadline, "2027-01-31T23:59:59")
        self.assertTrue(ad.driving_license_required)
        self.assertEqual(ad.municipality, "Malmö")
        self.assertEqual(ad.raw_must_have_languages, ["Engelska"])
        self.assertEqual(ad.raw_must_have_skills, ["Linux"])

    def test_prefers_application_details_url_and_strips_formatted_html_fallback(self):
        hit = {
            "id": "112233",
            "headline": "IT-tekniker",
            "employer": {"name": "Exempel AB"},
            "description": {"text": "", "text_formatted": "<p>Linux &amp; Docker</p><br><b>Drift</b>"},
            "workplace_address": {"city": "Stockholm"},
            "application_details": {"url": "https://apply.example.com/job/1"},
            "webpage_url": "https://arbetsformedlingen.se/platsbanken/annonser/112233",
            "driving_license_required": True,
        }
        ad = normalize_jobtech_hit(hit)
        self.assertEqual(ad.apply_url, "https://apply.example.com/job/1")
        self.assertEqual(ad.description, "Linux & Docker\n\nDrift")
        self.assertEqual(ad.municipality, "Stockholm")
        self.assertTrue(ad.driving_license_required)


if __name__ == "__main__":
    unittest.main()
