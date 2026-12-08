import ast
import tempfile
import unittest

from skillweaver.knowledge_base.skill_card import build_skill_views, prune_docstring, check_single_responsibility, skill_is_at_capacity
from skillweaver.evolution.versioned_store import VersionedSkillStore


class SkillCardTests(unittest.TestCase):
    def test_notes_between_contract_sections_and_soft_budget(self):
        returns = "Returns:\n    " + "schema_field: string\n    " * 200
        doc = "Find products.\n\nArgs:\n    query: search words\n\nMechanics observed on local site:\n    secret\n\n" + returns + "\nUsage log:\n    trial\n\nRaises:\n    ValueError: invalid query"
        result = prune_docstring(doc)
        self.assertNotIn("secret", result)
        self.assertNotIn("trial", result)
        self.assertIn(returns.strip(), result)
        self.assertIn("ValueError", result)

    def test_versions_preserve_notes_and_load_legacy(self):
        source = 'async def search(page, query: str):\n    """Find products.\n\n    Args:\n        query: search words\n\n    Returns:\n        list[dict]: products\n\n    Usage log:\n        historic trial\n    """\n    return [query]'
        card, notes = build_skill_views(source)
        self.assertNotIn("historic trial", card)
        self.assertIn("list[dict]", card)
        self.assertIn("historic trial", notes)
        store = VersionedSkillStore()
        first = store.submit_draft("search", source)
        store.promote("search", first.version)
        store.submit_draft("search", source.replace("historic trial", "new trial"), note="locator repaired")
        with tempfile.TemporaryDirectory() as directory:
            store.save(directory)
            restored = VersionedSkillStore.load(directory)
            latest = restored.get_latest_version("search")
            self.assertIn("historic trial", latest.maintainer_notes)
            self.assertIn("locator repaired", latest.maintainer_notes)
            self.assertEqual(restored.get_active_verified("search").caller_card, card)

    def test_capacity_and_return_contract(self):
        self.assertTrue(skill_is_at_capacity("async def skill(page, a, b, c, d, e, f):\n    return []"))
        old = ast.parse("async def skill(page):\n    return []").body[0]
        changed = ast.parse("async def skill(page):\n    return {}").body[0]
        self.assertTrue(check_single_responsibility(changed, old))

    def test_upgrade_rejects_new_modes_but_accepts_legacy_repair(self):
        old = ast.parse('async def search(page, query):\n    """Find products."""\n    return [query]').body[0]
        new = ast.parse('async def search(page, query, mode="one"):\n    """MODE 1 lists. MODE 2 returns a dict."""\n    return [query]').body[0]
        self.assertTrue(check_single_responsibility(new, old))
        self.assertFalse(check_single_responsibility(new, new))
