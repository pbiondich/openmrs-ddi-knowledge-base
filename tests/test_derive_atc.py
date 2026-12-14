"""Salt-form ATC lookup (issue #12): the name test that decides whether a precise-ingredient form is the
ingredient's own substance, and what the committed cache and knowledge base hold as a result. Offline."""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from derive_atc import load_synonyms, same_substance, substance_key  # noqa: E402
from query_kb import KB  # noqa: E402


class SameSubstanceTest(unittest.TestCase):
    def test_a_salt_or_acid_form_is_the_ingredient(self):
        for form, ingredient in (("tiotropium bromide", "tiotropium"), ("levothyroxine sodium", "levothyroxine"),
                                 ("valproic acid", "valproate"), ("alendronic acid", "alendronate"),
                                 ("glutamic acid hydrochloride", "glutamate"), ("edetate disodium", "edetic acid"),
                                 ("olmesartan medoxomil", "olmesartan"),
                                 ("pentosan polysulphate sodium", "pentosan polysulfate")):
            self.assertTrue(same_substance(form, ingredient, ["unrelated row name"]), form)

    def test_a_form_naming_the_knowledge_base_drug_is_accepted(self):
        self.assertTrue(same_substance("chloral hydrate", "trichloroacetaldehyde", ["Chloral hydrate"]))
        self.assertTrue(same_substance("azelaic acid", "azelate", ["Azelaic acid", "Azelaic acid (topical)"]))
        self.assertTrue(same_substance("flortaucipir F-18", "flortaucipir", ["Flortaucipir F-18"]))

    def test_a_different_agent_is_refused(self):
        for form, ingredient, rows in (
                ("isosorbide mononitrate", "isosorbide", ["Isosorbide"]),                  # a nitrate, not the diuretic
                ("gallium 67 citrate", "gallium", ["Gallium citrate ga-67", "Gallium nitrate"]),
                ("iobenguane I-123", "3-iodobenzylguanidine", ["Iobenguane (I-123)", "Iobenguane (I-131)"]),
                ("C1 esterase inhibitor (human)", "C1 esterase inhibitor", ["Conestat alfa", "Human C1-esterase inhibitor"]),
                ("glycerylphosphorylcholine", "choline", ["Choline salicylate"]),
                ("sodium iodide I123", "sodium iodide", ["Sodium iodide"]),
                ("cellulose, oxidized", "cellulose", ["Sodium cellulose phosphate"])):
            self.assertFalse(same_substance(form, ingredient, rows), form)


class SaltFormCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kb = KB.load(os.path.join(ROOT, "out", "ddi_knowledge_base.json"))
        with open(os.path.join(ROOT, "src", "atc_cache.jsonl")) as f:
            cls.cache = {r["rxcui"]: r for r in map(json.loads, f)}
        with open(os.path.join(ROOT, "src", "atc_form_synonyms.json")) as f:
            cls.doc = json.load(f)
        cls.synonyms = load_synonyms()

    def test_issue_drugs_carry_their_level_5_code(self):
        for name, code in (("Tiotropium", "R03BB04"), ("Levothyroxine", "H03AA01"), ("Valproic acid", "N03AG01")):
            self.assertEqual(self.kb.resolve_one(name)["atc"], [code], name)

    def test_refused_and_combination_only_drugs_stay_without_a_code(self):
        # Isosorbide must not take isosorbide mononitrate's C01DA14; lopinavir and bictegravir have a WHO code
        # only inside a combination, which is not the ingredient's own.
        for name in ("Isosorbide", "Lopinavir", "Bictegravir"):
            self.assertEqual(self.kb.resolve_one(name)["atc"], [], name)

    def test_every_form_derived_code_records_its_form_and_passes_the_name_test(self):
        via = {rx: r for rx, r in self.cache.items() if "via" in r}
        self.assertGreater(len(via), 50)
        for rx, r in via.items():
            rows = self.kb.resolve("rxcui:" + rx)
            self.assertTrue(r["atc"], rx)
            for form in r["via"]:
                self.assertTrue((rx, form["rxcui"]) in self.synonyms
                                or same_substance(form["name"], rows[0]["rxnorm_name"], [d["name"] for d in rows]),
                                (rx, form["name"]))

    def test_confirmed_synonym_forms_give_the_drug_the_code_who_names_it_by(self):
        # ursodiol is ursodeoxycholic acid: the name test cannot see it, so each entry cites the WHO ATC index,
        # whose name for the code must be the knowledge-base drug's own name or that of a CIEL concept linked
        # to it (WHO's "sodium picosulfate" is the salt of the row named "Picosulfuric acid").
        self.assertEqual(len(self.doc["entries"]), 4)
        for e in self.doc["entries"]:
            rows = self.kb.resolve("rxcui:" + e["rxcui"])
            self.assertEqual({d["rxnorm_name"] for d in rows}, {e["rxnorm_name"]}, e)
            self.assertIn(e["atc"], e["source"])
            for d in rows:
                self.assertEqual(d["atc"], [e["atc"]], d["name"])
                known = {substance_key(d["name"])} | {substance_key(c["name"]) for c in d["ciel"] if c["name"]}
                self.assertIn(substance_key(e["who_name"]), known, d["name"])


if __name__ == "__main__":
    unittest.main()
