import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _flatten(text: str) -> str:
    """Make glossary wording comparable to prose with inline Markdown markup."""
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _without_literal_artifact_names(text: str) -> str:
    """Ignore historical filenames; they are paths, not domain vocabulary."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    return re.sub(r"`[^`\n]+`", " ", text)


class DomainDocumentationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.readme = _flatten(_read("README.md"))
        cls.glossary = _flatten(_read("GLOSSARY.md"))
        cls.readme_folded = cls.readme.casefold()
        cls.glossary_folded = cls.glossary.casefold()

    def test_readme_uses_glossary_definitions_for_the_reviewed_terms(self):
        defining_phrases = {
            "Event": "An Event is a Replay marker, a Candidate, or a Race start",
            "Include": "the review choice on an Event that decides whether a Recording run captures it",
            "Replay marker": "incident marker iRacing stored in the replay tape",
            "Candidate": "telemetry-derived Event offered for review",
            "Race start": "synthetic Event that marks the race start",
            "Native clip": "untouched video file that iRacing's recorder produced",
            "Combined video": "One video assembled from Native clips",
            "Final video": "overlaid output the app presents when a Recording run finishes",
            "Overlay": "presentation layer of a Final video",
            "Native-only mode": "diagnostic mode that produces Native clips and a Combined video but no Final video",
        }
        for term, phrase in defining_phrases.items():
            with self.subTest(term=term):
                self.assertIn(
                    phrase.casefold(), self.glossary_folded, f"glossary wording changed for {term}"
                )
                self.assertIn(
                    phrase.casefold(),
                    self.readme_folded,
                    f"README must use the glossary wording for {term}",
                )

    def test_readme_states_default_visibility_and_hide_excluded_opt_in(self):
        demo = self.readme.split("## Demo", 1)[1].split("![irHighlights review window]", 1)[0]
        folded = demo.casefold()
        for phrase in (
            "every Event is listed by default",
            "excluded Events stay visible but dimmed",
            "Hide excluded is an explicit opt-in view toggle",
            "turning it off restores them",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase.casefold(), folded)
        self.assertNotIn(
            "no Review filter or scan scope hides a row", self.readme_folded
        )

    def test_readme_states_the_recorder_broadcast_and_windows_boundaries(self):
        self.assertIn("iRacing's recorder is the only video source".casefold(), self.readme_folded)
        self.assertRegex(self.readme, r"supported broadcast (commands|interface)", re.I)
        self.assertTrue(
            "Windows-only" in self.readme or "windows only" in self.readme.lower(),
            "README must state the app is Windows-only",
        )

    def test_readme_keeps_the_canonical_candidate_kind_names(self):
        for kind in (
            "Spin",
            "Off-track",
            "Near-miss candidate",
            "Player incident count",
        ):
            with self.subTest(kind=kind):
                self.assertIn(kind, self.readme)

    def test_docs_do_not_mention_the_removed_candidate_kind(self):
        for label, text in (
            ("README", self.readme_folded),
            ("GLOSSARY", self.glossary_folded),
        ):
            with self.subTest(doc=label):
                self.assertNotIn("possible crash", text)
                self.assertNotIn("acceleration spike", text)

    def test_readme_does_not_use_avoided_terms_as_domain_vocabulary(self):
        prose = _without_literal_artifact_names(self.readme).lower()
        self.assertIsNone(
            re.search(r"\bhighlights?\b", prose), "README must not use 'highlight' as a domain term"
        )
        for avoided in (
            "official incident",
            "verified incident",
            "steward finding",
            "telemetry hint",
            "detected incident",
            "raw clip",
            "raw combine",
            "event name",
        ):
            with self.subTest(term=avoided):
                self.assertNotIn(avoided, prose)

    def test_readme_workflow_describes_controls_and_title_connection_icon(self):
        workflow = self.readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        folded = workflow.casefold()
        self.assertIn("controls", folded)
        self.assertIn("check iracing", folded)
        self.assertIn("connection icon", folded)
        self.assertIn("title", folded)
        self.assertIn("record selected native clips", folded)
        self.assertIn("stop safely", folded)

    def test_readme_workflow_describes_inline_advanced_options_and_persisted_view_state(self):
        workflow = self.readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        self.assertIn("advanced options", workflow.casefold())
        self.assertIn("race start clip", workflow.casefold())

        settings_section = self.readme.split("## Settings and safety", 1)[1]
        folded = settings_section.casefold()
        self.assertIn("advanced options", folded)
        self.assertIn("view state", folded)
        self.assertIn("recording run", folded)

    def test_readme_advanced_strip_claim_is_limited_to_two_sections(self):
        workflow = self.readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        folded = workflow.casefold()
        self.assertNotIn("each section ends in an inline advanced options strip", folded)
        self.assertIn(
            "only candidate thresholds and overlay end in an inline advanced options strip",
            folded,
        )

    def test_readme_workflow_describes_retroactive_review_filters(self):
        workflow = self.readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        folded = workflow.casefold()
        self.assertIn("review filters", folded)
        self.assertIn("review toolbar", folded)
        self.assertIn("event types drawer", folded)
        self.assertIn("include", folded)
        self.assertIn("dimmed", folded)
        self.assertIn("does not change what discovery produces", folded)
        self.assertNotIn("source toggle", self.readme_folded)

    def test_readme_describes_persisted_driver_filter_settings(self):
        settings_section = self.readme.split("## Settings and safety", 1)[1]
        folded = settings_section.casefold()
        for phrase in (
            "atomic JSON settings store",
            "excluded_drivers",
            "hide_excluded",
            "event_types_expanded",
            "drivers_expanded",
            "car index and the driver name iRacing reported",
            "no exclusions",
            "Hide excluded off",
            "both drawers collapsed",
            "older settings files",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase.casefold(), folded)

    def test_readme_describes_drivers_drawer_and_driver_inclusion(self):
        workflow = self.readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        folded = workflow.casefold()
        for phrase in (
            "Drivers to include",
            "before any scan",
            "at least one of those drivers is selected",
            "bounded, scrollable list",
            "search",
            "All / None buttons",
            "N of M included",
            "editing an Event's Drivers cell does not change the filter",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase.casefold(), folded)

    def test_readme_does_not_document_a_second_event_type_source_list(self):
        workflow = self.readme.split("## Normal workflow", 1)[1].split("## Output", 1)[0]
        folded = workflow.casefold()
        self.assertIn("same source list used by discovery", folded)
        self.assertIn("no separate Event type list".casefold(), folded)
        self.assertNotIn("source toggle", self.readme_folded)

    def test_agent_docs_reference_the_glossary_and_the_adrs(self):
        agent_docs = _read("AGENTS.md") + _read("docs/agents/domain.md")
        self.assertIn("GLOSSARY.md", agent_docs)
        self.assertIn("docs/adr/", agent_docs)


if __name__ == "__main__":
    unittest.main()
