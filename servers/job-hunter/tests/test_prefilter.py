"""Unit tests for deterministic pre-filtering and metadata tagging."""

from __future__ import annotations

import unittest

from jobhunter.models import JobAd
from jobhunter.prefilter import prefilter_ad


def _make_ad(
    headline: str = "Junior Linux Operations Technician",
    description: str = "Vi söker en person som vill arbeta med Linux, Docker och IT-drift.",
    municipality: str = "Växjö",
    region: str = "Kronobergs län",
    driving_license_required: bool = False,
) -> JobAd:
    return JobAd(
        source="jobtech",
        external_id="12345",
        headline=headline,
        employer="Test AB",
        description=description,
        municipality=municipality,
        region=region,
        driving_license_required=driving_license_required,
    )


class TestPrefilterClearance(unittest.TestCase):
    def test_clearance_terms_rejected_with_reason(self):
        cases = [
            "Tjänsten kräver svenskt medborgarskap.",
            "Säkerhetsprövning genomförs före anställning.",
            "Registerkontroll ingår i rekryteringsprocessen.",
            "Vi tillämpar säkerhetsskyddsavtal (SUA).",
            "Befattningen är krigsplacerad.",
            "Rollen omfattas av 3 kap. säkerhetsskyddslagen.",
        ]
        for body in cases:
            with self.subTest(body=body):
                res = prefilter_ad(_make_ad(description=f"Linux drift. {body}"))
                self.assertFalse(res.accepted)
                self.assertIsNotNone(res.reject_reason)
                self.assertTrue(res.reject_reason.startswith("clearance:"))

    def test_unrelated_3_kap_not_rejected(self):
        ad = _make_ad(
            description="Vi följer 3 kap. arbetsmiljölagen och arbetar med Linux och Docker."
        )
        res = prefilter_ad(ad)
        self.assertTrue(res.accepted)
        self.assertIsNone(res.reject_reason)

    def test_lowercase_sua_not_rejected(self):
        ad = _make_ad(description="Linux operations role using sua tools internally.")
        res = prefilter_ad(ad)
        self.assertTrue(res.accepted)


class TestPrefilterSeniority(unittest.TestCase):
    def test_senior_and_compound_swedish_titles_rejected(self):
        titles = [
            "Senior Linux Admin",
            "Seniora utvecklare (DevOps)",
            "Driftchef",
            "IT-chef",
            "Systemarkitekt",
            "Cloud Architect",
            "Lead Platform Engineer",
        ]
        for title in titles:
            with self.subTest(title=title):
                res = prefilter_ad(_make_ad(headline=title))
                self.assertFalse(res.accepted)
                self.assertIsNotNone(res.reject_reason)
                self.assertTrue(res.reject_reason.startswith("senior_title:"))

    def test_seniority_words_in_body_do_not_reject_junior_ad(self):
        ad = _make_ad(
            headline="Junior Drifttekniker",
            description=(
                "Du rapporterar till vår IT-chef och kommer att jobba med seniora arkitekter "
                "i vårt team för Linux, Docker och IT-drift."
            ),
        )
        res = prefilter_ad(ad)
        self.assertTrue(res.accepted)
        self.assertIsNone(res.reject_reason)


class TestPrefilterKeywordsAndTags(unittest.TestCase):
    def test_positive_ops_and_datacenter_keywords_pass(self):
        cases = [
            ("Data Center Technician", "Maintain server racks and hardware."),
            ("Operations Center Analyst", "24/7 monitoring and incident triage."),
            ("IT-drift tekniker", "Dagligt arbete med servrar och övervakning."),
            ("Plattform Engineer", "Automate deployments and reliability."),
            ("Linux Technician", "Manage Debian workstations."),
        ]
        for title, body in cases:
            with self.subTest(title=title):
                res = prefilter_ad(_make_ad(headline=title, description=body))
                self.assertTrue(res.accepted)
                self.assertTrue(res.matched_keywords)

    def test_early_career_word_without_core_infra_rejected(self):
        ad = _make_ad(
            headline="Junior Frontend Developer",
            description="React, TypeScript, CSS and Figma experience.",
        )
        res = prefilter_ad(ad)
        self.assertFalse(res.accepted)
        self.assertEqual(res.reject_reason, "no_positive_keyword")
        self.assertIn("junior", res.matched_keywords)

    def test_location_tier_tags_all_of_sweden_without_rejecting(self):
        vxo = prefilter_ad(_make_ad(municipality="Växjö", region="Kronobergs län"))
        self.assertTrue(vxo.accepted)
        self.assertEqual(vxo.location_tier, "priority")

        umea = prefilter_ad(_make_ad(municipality="Umeå", region="Västerbottens län"))
        self.assertTrue(umea.accepted)
        self.assertEqual(umea.location_city, "Umeå")
        self.assertEqual(umea.location_tier, "other_sweden")

        remote = prefilter_ad(
            _make_ad(
                municipality="Umeå",
                region="Västerbottens län",
                description="Linux engineer, 100% distans / remote work anywhere in Sweden.",
            )
        )
        self.assertTrue(remote.accepted)
        self.assertEqual(remote.work_mode, "remote")
        self.assertEqual(remote.location_tier, "priority")

    def test_fluent_swedish_and_b_license_tags(self):
        ad = _make_ad(
            description="Vi arbetar med Linux. Du talar flytande svenska och har B-körkort.",
            driving_license_required=False,
        )
        res = prefilter_ad(ad)
        self.assertTrue(res.accepted)
        self.assertTrue(res.fluent_swedish_flag)
        self.assertTrue(res.b_license_required)
        self.assertEqual(res.ad_language_guess, "sv")

        api_lic = prefilter_ad(
            _make_ad(
                description="Work with Linux and Docker in an international team.",
                driving_license_required=True,
            )
        )
        self.assertTrue(api_lic.b_license_required)
        self.assertEqual(api_lic.ad_language_guess, "en")


if __name__ == "__main__":
    unittest.main()
