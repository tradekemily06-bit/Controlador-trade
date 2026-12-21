from __future__ import annotations

import unittest

from core.unified_intelligence import ApplicationArea, UnifiedIntelligence, VISIBLE_APPLICATION_AREAS
from integration.unified_ecosystem_application import UnifiedEcosystemApplication


class UnifiedIntelligenceTests(unittest.TestCase):
    def test_seven_visible_areas_share_one_intelligence(self):
        intelligence = UnifiedIntelligence()
        self.assertEqual(len(intelligence.areas), 7)
        self.assertEqual(
            {area.area for area in intelligence.areas},
            set(VISIBLE_APPLICATION_AREAS),
        )
        self.assertEqual(intelligence.architecture_status()["architecture"], "ONE_SHARED_INTELLIGENCE")
        self.assertEqual(intelligence.architecture_status()["visible_area_count"], 7)
        self.assertIn("decision_memory", intelligence.architecture_status()["internal_capabilities"])

    def test_memory_is_the_seventh_visible_area(self):
        intelligence = UnifiedIntelligence()
        self.assertIn(ApplicationArea.MEMORY, VISIBLE_APPLICATION_AREAS)
        self.assertIn("decision_memory", intelligence.architecture_status()["internal_capabilities"])
        route = intelligence.route(area=ApplicationArea.MEMORY, task="consultar")
        self.assertEqual(route.area, ApplicationArea.MEMORY)
        self.assertFalse(route.execution_authorized)

    def test_senior_knowledge_is_internal_not_an_eighth_area(self):
        intelligence = UnifiedIntelligence()
        status = intelligence.architecture_status()
        self.assertEqual(status["internal_knowledge"]["senior_experience_baseline_years"], 45)
        self.assertTrue(status["internal_knowledge"]["experience_open_ended"])
        self.assertNotIn("senior_experience", {area.area.value for area in intelligence.areas})

    def test_all_routes_are_non_executing(self):
        intelligence = UnifiedIntelligence()
        for area in VISIBLE_APPLICATION_AREAS:
            route = intelligence.route(area=area, task="consultar")
            self.assertFalse(route.execution_authorized)
            self.assertIn("shared_intelligence", route.selected_capabilities)

    def test_unconnected_area_is_not_falsely_reported_as_connected(self):
        app = UnifiedEcosystemApplication()
        result = app.handle(area=ApplicationArea.TAX_RESERVE, task="consultar fila Brasil")
        self.assertEqual(result["status"], "NOT_CONNECTED")
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(app.architecture()["all_area_handlers_registered"])

    def test_handler_cannot_submit_orders_or_claim_execution_authority(self):
        app = UnifiedEcosystemApplication()
        app.register_handler(
            ApplicationArea.ECOSYSTEM_ASSISTANT,
            lambda task, context, intelligence: {"order_submitted": True},
        )
        with self.assertRaises(ValueError):
            app.handle(area=ApplicationArea.ECOSYSTEM_ASSISTANT, task="executar")

    def test_unknown_area_is_rejected(self):
        with self.assertRaises(ValueError):
            UnifiedIntelligence().route(area="other", task="consultar")


if __name__ == "__main__":
    unittest.main()
