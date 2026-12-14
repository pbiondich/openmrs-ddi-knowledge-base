"""
derive_atc.py — (re)derive each drug's ATC codes from RxNorm, at level-5 granularity.

Produces src/atc_cache.jsonl (rxcui -> [ATC codes]), one of the committed build
inputs that build_kb.py joins into the drugs table. Run this to refresh ATC when
the drug set changes; it needs network (RxNav).

IMPORTANT — level-5, not level-4. The module's DrugSafetyValidator and order
matcher key on RxNorm level-5 *substance* codes (7 chars, e.g. C09AA03). An
earlier version used RxClass `class/byRxcui?relaSource=ATC`, which returns level-4
*subgroup* codes (5 chars, e.g. C09AA); that mismatch made the same-drug skip miss
and fired a false duplicate-therapy warning on the patient's own drug. The correct
source is the RxNorm ATC *property* (`property.json?propName=ATC`), which carries
the level-5 codes. build_kb.py enforces the level-5 invariant, so a regression here
fails the build rather than shipping quietly.

SALT FORMS (issue #12). RxNorm leaves the ATC property off some ingredients and
carries it on a precise-ingredient form instead: tiotropium (69120) has none while
tiotropium bromide (393575) has R03BB04; levothyroxine sodium, valproic acid and
ursodiol are the same. So an ingredient with no code of its own takes the level-5
codes of its related PIN concepts, but only of a form that names the same
substance: a PIN can also be a different agent (isosorbide's is isosorbide
mononitrate, a nitrate; gallium's is the gallium-67 imaging agent). same_substance()
decides, by comparing names with salt words dropped; a form it refuses is written
to src/atc_forms_rejected.json for review rather than used. A form that is the same
substance under another name (ursodiol for ursodeoxycholic acid) is accepted when
src/atc_form_synonyms.json lists it with its WHO ATC index entry. The cache row
records the form a code came from under "via".
"""
import subprocess, json, os, re
from concurrent.futures import ThreadPoolExecutor, as_completed

RX = "https://rxnav.nlm.nih.gov/REST"
CACHE = "src/atc_cache.jsonl"
REJECTED = "src/atc_forms_rejected.json"
SYNONYMS = "src/atc_form_synonyms.json"
ATC_LEVEL5_LEN = 7

# Words that make a salt, hydrate or prodrug ester of the same substance. Deliberately without
# "mononitrate"/"dinitrate": isosorbide mononitrate is a different drug from isosorbide.
SALT_WORDS = frozenset("""sodium disodium potassium dipotassium calcium magnesium hydrochloride dihydrochloride
hydrobromide bromide chloride acetate citrate tartrate maleate fumarate succinate sulfate phosphate mesylate
tosylate besylate isethionate anhydrous monohydrate dihydrate hydrate medoxomil acid""".split())
# The knowledge base's route suffixes, "Azelaic acid (topical)": the same substance by another route.
ROUTE_WORDS = frozenset("topical ophthalmic nasal otic".split())


def substance_key(name):
    """A name reduced to its substance: punctuation, salt and route words and word order dropped, and the
    acid and its anion spelled alike (alendronic acid = alendronate, polysulphate = polysulfate). Anything
    else stays, so "(recombinant)", "I-123" and "mononitrate" still tell two agents apart."""
    words = re.sub(r"[^a-z0-9]+", " ", name.lower()).split()
    return " ".join(sorted(re.sub(r"(ic|ate)$", "", w.replace("ph", "f"))
                           for w in words if w not in SALT_WORDS and w not in ROUTE_WORDS))


def same_substance(form_name, ingredient_name, drug_names):
    """True when a precise-ingredient form names the ingredient itself (a salt of it), or names every
    knowledge-base drug carried on that ingredient's RxCUI. The second clause is what refuses a form that
    fits one row and not another: iobenguane I-123 against the I-123 and I-131 rows of one RxCUI."""
    key = substance_key(form_name)
    if not key:
        return False
    return key == substance_key(ingredient_name) or all(key == substance_key(n) for n in drug_names)


def fetch(path):
    out = subprocess.run(["curl", "-s", "--max-time", "30", RX + path], capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except Exception:
        return {}


def atc5(rx):
    codes = []
    for p in (fetch(f"/rxcui/{rx}/property.json?propName=ATC").get("propConceptGroup") or {}).get("propConcept") or []:
        c = p.get("propValue")
        if c and len(c) == ATC_LEVEL5_LEN and c not in codes:   # level-5 substance code only
            codes.append(c)
    return codes


def forms(rx):
    """The ingredient's precise-ingredient (PIN) concepts: its salts, and sometimes other agents."""
    return [(c["rxcui"], c["name"])
            for g in (fetch(f"/rxcui/{rx}/related.json?tty=PIN").get("relatedGroup") or {}).get("conceptGroup") or []
            for c in g.get("conceptProperties") or []]


def load_synonyms():
    """(ingredient rxcui, form rxcui) pairs confirmed as one substance under two names (ursodiol is
    ursodeoxycholic acid), which the name test cannot see. Each cites the WHO ATC index entry."""
    with open(SYNONYMS) as f:
        return {(e["rxcui"], e["form_rxcui"]) for e in json.load(f)["entries"]}


def derive(rx, ingredient_name, drug_names, synonyms=frozenset()):
    """(rx, codes, via, rejected): the ingredient's own codes, else those of its same-substance forms."""
    codes = atc5(rx)
    via, rejected = [], []
    if not codes:
        for form_rx, form_name in sorted(forms(rx)):
            form_codes = atc5(form_rx)
            if not form_codes:
                continue
            if (rx, form_rx) in synonyms or same_substance(form_name, ingredient_name, drug_names):
                via.append({"rxcui": form_rx, "name": form_name})
                codes += [c for c in form_codes if c not in codes]
            else:
                rejected.append({"rxcui": form_rx, "name": form_name, "atc": form_codes})
    return rx, sorted(codes) if via else codes, via, rejected


def main():
    drugs = [d for d in json.load(open("out/ddi_knowledge_base.json"))["drugs"] if d.get("rxcui")]
    ingredient, rows = {}, {}
    for d in drugs:
        ingredient[d["rxcui"]] = d["rxnorm_name"] or d["name"]
        rows.setdefault(d["rxcui"], []).append(d["name"])
    rxcuis = sorted(ingredient)
    synonyms = load_synonyms()

    result = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(derive, r, ingredient[r], rows[r], synonyms) for r in rxcuis]
        for n, fut in enumerate(as_completed(futs), 1):
            rx, codes, via, rejected = fut.result()
            result[rx] = (codes, via, rejected)
            if n % 400 == 0:
                print(f"  {n}/{len(rxcuis)}")

    with open(CACHE, "w") as f:
        for rx in rxcuis:                       # stable rxcui order
            codes, via, _ = result[rx]
            row = {"rxcui": rx, "atc": codes}
            if via:
                row["via"] = via
            f.write(json.dumps(row) + "\n")
    refused = {rx: {"ingredient": ingredient[rx], "drugs": rows[rx], "forms": result[rx][2]}
               for rx in rxcuis if result[rx][2]}
    json.dump({"description": "Precise-ingredient forms that carry an ATC code derive_atc.py did not give to the "
                              "ingredient, because the form does not name the same substance as the ingredient or "
                              "as every drug on its RxCUI. Kept for review (issue #12).",
               "count": len(refused), "rejected": refused}, open(REJECTED, "w"), indent=1)

    lens = {}
    for codes, _, _ in result.values():
        for c in codes:
            lens[len(c)] = lens.get(len(c), 0) + 1
    withatc = sum(1 for r in rxcuis if result[r][0])
    viaform = sum(1 for r in rxcuis if result[r][1])
    print(f"wrote {CACHE}: {withatc}/{len(rxcuis)} rxcuis with >=1 ATC ({viaform} through a salt form, "
          f"{len(refused)} with a form refused) | code-length dist: {lens}")
    assert set(lens) <= {ATC_LEVEL5_LEN}, f"ATC codes must be level-5 ({ATC_LEVEL5_LEN} chars); got {lens}"


if __name__ == "__main__":
    main()
