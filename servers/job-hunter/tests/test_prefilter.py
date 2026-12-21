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
            "Erfaren systemutvecklare Backend",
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

    def test_non_infra_titles_rejected_unless_title_has_core_infra_keyword(self):
        rejected_cases = [
            (
                "Systemutvecklare (fullstack) till Kungliga biblioteket",
                "Linux, infrastruktur och DevOps är meriterande.",
            ),
            (
                "Embedded Software Developer – IoT",
                "C/C++, firmware, Linux och nätverk.",
            ),
        ]
        for title, body in rejected_cases:
            with self.subTest(title=title):
                res = prefilter_ad(_make_ad(headline=title, description=body))
                self.assertFalse(res.accepted)
                self.assertIsNotNone(res.reject_reason)
                self.assertTrue(res.reject_reason.startswith("non_infra_title:"))

        hybrid_ok = prefilter_ad(
            _make_ad(
                headline="Embedded Linux Platform Engineer",
                description="Build Debian images and automation pipelines.",
            )
        )
        self.assertTrue(hybrid_ok.accepted)
        self.assertIsNone(hybrid_ok.reject_reason)

        sv_fullstack = prefilter_ad(
            _make_ad(
                headline="Fullstackutvecklare",
                description="TypeScript, React, Linux och Docker.",
            )
        )
        self.assertFalse(sv_fullstack.accepted)
        self.assertTrue((sv_fullstack.reject_reason or "").startswith("non_infra_title:"))

    def test_single_broad_body_keyword_rejected_but_two_or_title_accept(self):
        pool = prefilter_ad(
            _make_ad(
                headline="Pooltekniker - Växjö",
                description="Du blir en del av vårt nätverk av kunniga kollegor inom poolservice.",
            )
        )
        self.assertFalse(pool.accepted)
        self.assertEqual(pool.reject_reason, "no_positive_keyword")

        dotnet = prefilter_ad(
            _make_ad(
                headline="AI-driven Systemutvecklare inom .NET/C#",
                description="Bygg affärssystem ovanpå befintlig infrastruktur i SQL Server.",
            )
        )
        self.assertFalse(dotnet.accepted)
        self.assertEqual(dotnet.reject_reason, "no_positive_keyword")

        ops_title = prefilter_ad(
            _make_ad(
                headline="Operations Center Analyst",
                description="24/7 monitoring and incident triage.",
            )
        )
        self.assertTrue(ops_title.accepted)

        two_broad = prefilter_ad(
            _make_ad(
                headline="IT Associate",
                description="Work with cloud and network fundamentals in our team.",
            )
        )
        self.assertTrue(two_broad.accepted)


class TestPrefilterKeywordsAndTags(unittest.TestCase):
    def test_bare_remote_access_or_support_does_not_tag_work_mode_remote(self):
        ad = _make_ad(
            headline="IT & networking technician",
            description=(
                "Perform remote troubleshooting and remote access support at our Gothenburg office. "
                "NOC and network operations duties."
            ),
            municipality="Göteborg",
            region="Västra Götalands län",
        )
        res = prefilter_ad(ad)
        self.assertTrue(res.accepted)
        self.assertEqual(res.work_mode, "onsite_or_unspecified")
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
            headline="Junior Software Developer",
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

        sv_remote = prefilter_ad(
            _make_ad(
                municipality="",
                region="",
                description=(
                    "Linux-servrar och Docker. Du väljer själv om du vill arbeta på distans "
                    "var som helst i Sverige, på kontoret i Sundsvall eller kombinera båda."
                ),
            )
        )
        self.assertTrue(sv_remote.accepted)
        self.assertEqual(sv_remote.work_mode, "remote")
        self.assertEqual(sv_remote.location_tier, "priority")

        sv_hybrid = prefilter_ad(
            _make_ad(
                municipality="Umeå",
                region="Västerbottens län",
                description="Linux-drift med möjlighet att arbeta delvis på distans.",
            )
        )
        self.assertTrue(sv_hybrid.accepted)
        self.assertEqual(sv_hybrid.work_mode, "hybrid")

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
